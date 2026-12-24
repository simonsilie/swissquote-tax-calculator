from dataclasses import dataclass
from pathlib import Path

import polars as pl
from loguru import logger

from taxes import columns
from taxes.currency_conversion import apply_fx_rates_daily
from taxes.fx_rates import DailyFXRateFetcher, FXRateFetcher
from taxes.result import DividendSummary, FundDistributionSummary, InterestSummary, Result, StockSalesSummary
from taxes.stock_sales import calculate_realized_stock_results
from taxes.transactions import detect_tax_year, load_csv
from taxes.withholding_tax import (
    FUND_FORM,
    DOMESTIC_SHARE_FORM,
    FOREIGN_SHARE_FORM,
    TEILFREISTELLUNG_RATES,
    SecurityTaxRules,
    WithholdingTaxSummary,
    cancel_domestic_tax_reversals,
    classify_embedded_withholding_taxes,
    classify_standalone_withholding_taxes,
    load_security_tax_rules,
    tag_dividend_forms,
)

DIVIDEND_TYPES: list[str] = ["Dividende"]
INTEREST_TYPES: list[str] = ["Zinsen auf Einlagen"]
WITHHOLDING_TAX_TYPES: list[str] = ["Steuerrückbehalt", "Quellensteuer", "Withholding Tax"]
PURCHASE_TYPES: list[str] = ["Kauf"]
SALE_TYPES: list[str] = ["Verkauf"]
DEFAULT_WITHHOLDING_TAX_RULES_FILE = Path("withholding-tax-rules.toml")


@dataclass
class TaxConfig:
    csv_file: Path
    tax_year: int | None = None
    round_amount: bool = False
    withholding_tax_rules_path: Path | None = None
    fx_fetcher: FXRateFetcher | None = None


def calculate_taxes(config: TaxConfig) -> Result:
    """Load the configured CSV and rules file and evaluate them."""
    rules = _load_rules(config.withholding_tax_rules_path)
    transactions = load_csv(config.csv_file, config.tax_year)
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
    transactions = transactions.filter(pl.col(columns.DATE).dt.year() <= tax_year)
    transactions = _convert_to_eur(transactions, fetcher)
    _reject_fund_sales(transactions, rules)
    stock_sales = _summarize_stock_sales(transactions, tax_year)

    tax_year_transactions = transactions.filter(pl.col(columns.DATE).dt.year() == tax_year)
    standalone_transactions, standalone_tax_summary = classify_standalone_withholding_taxes(
        _of_types(tax_year_transactions, WITHHOLDING_TAX_TYPES), rules
    )
    dividend_transactions, dividend_tax_summary = classify_embedded_withholding_taxes(
        _of_types(tax_year_transactions, DIVIDEND_TYPES), rules
    )
    net_dividends, net_standalone = cancel_domestic_tax_reversals(dividend_transactions, standalone_transactions)
    if net_dividends is not dividend_transactions:
        dividend_tax_summary = dividend_tax_summary.with_domestic_amounts(net_dividends)
    if net_standalone is not standalone_transactions:
        standalone_tax_summary = standalone_tax_summary.with_domestic_amounts(net_standalone)
    dividends = _summarize_dividends(net_dividends, net_standalone, dividend_tax_summary, rules)
    interest = _summarize_interest(_of_types(tax_year_transactions, INTEREST_TYPES), rules)

    return Result(
        tax_year=tax_year,
        config=config,
        df=transactions,
        tax_year_df=tax_year_transactions,
        dividends=dividends,
        interest=interest,
        stock_sales=stock_sales,
        withholding_tax_transactions=net_standalone,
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


def _reject_fund_sales(transactions: pl.DataFrame, rules: SecurityTaxRules) -> None:
    """Abort on sales of securities flagged ``instrument = "fund"``.

    They need fund-specific treatment (Anlage KAP-INV, Teilfreistellung);
    reporting them as ordinary Aktiengewinne would be wrong.
    """
    if columns.ISIN not in transactions.columns:
        return
    fund_sale_isins = (
        rules.get_rules_for_isins(_of_types(transactions, SALE_TYPES)[columns.ISIN])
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
    tax_year: int,
) -> StockSalesSummary:
    """Match sales against purchases through the tax year, then keep the sales of the tax year."""
    try:
        sales = calculate_realized_stock_results(transactions, PURCHASE_TYPES, SALE_TYPES)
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


def _summarize_dividends(
    dividends: pl.DataFrame, standalone_taxes: pl.DataFrame, tax_summary: WithholdingTaxSummary, rules: SecurityTaxRules
) -> DividendSummary:
    tagged = tag_dividend_forms(dividends, rules)
    domestic_shares = tagged.filter(pl.col(columns.FORM) == DOMESTIC_SHARE_FORM)
    foreign_shares = tagged.filter(pl.col(columns.FORM) == FOREIGN_SHARE_FORM)
    funds = tagged.filter(pl.col(columns.FORM) == FUND_FORM)
    capital_gains_tax = pl.col(columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR)
    has_domestic_tax = (
        capital_gains_tax > 0 if columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR in domestic_shares else pl.lit(False)
    )
    unresolved = pl.lit(False)
    if columns.ISIN in domestic_shares.columns and not standalone_taxes.is_empty():
        isin = pl.col(columns.ISIN).cast(pl.String).str.to_uppercase()
        date = pl.col(columns.DATE).dt.date()
        payment = pl.struct(isin, date)
        dividend_dates = (
            domestic_shares.select(isin, date)
            .group_by(columns.ISIN)
            .agg(pl.col(columns.DATE).unique().alias("_dividend_dates"))
        )
        dates = pl.col("_dividend_dates")
        balances = (
            standalone_taxes.filter(capital_gains_tax != 0)
            .select(isin, date, columns.NET_AMOUNT_EUR)
            .join(dividend_dates, on=columns.ISIN)
            .with_columns(
                pl.when(dates.list.contains(pl.col(columns.DATE)))
                .then(pl.col(columns.DATE))
                .when(dates.list.len() == 1)
                .then(dates.list.first())
                .alias(columns.DATE)
            )
            .group_by(columns.ISIN, columns.DATE)
            .agg(pl.col(columns.NET_AMOUNT_EUR).sum().alias("_tax_cash_flow"))
        )
        cash_flow = pl.col("_tax_cash_flow")
        charged = balances.filter(pl.col(columns.DATE).is_not_null() & (cash_flow < 0))
        has_charge = payment.is_in(charged.select(pl.struct(columns.ISIN, columns.DATE)).to_series().implode())
        # A net credit on its own can reverse a charge assigned to another dividend of the same ISIN.
        unassigned = balances.filter((pl.col(columns.DATE).is_null() & (cash_flow != 0)) | (cash_flow > 0))
        ambiguous = isin.is_in(unassigned[columns.ISIN].implode()) | (has_charge & (pl.len().over(isin, date) > 1))
        unresolved = ambiguous & ~has_domestic_tax
        has_domestic_tax |= has_charge & ~ambiguous

    fund_totals: dict[str | None, float] = {}
    for fund_type, gross in funds.select(columns.FUND_TYPE, columns.GROSS_AMOUNT_EUR).iter_rows():
        fund_totals[fund_type] = fund_totals.get(fund_type, 0.0) + float(gross or 0.0)
    fund_distributions = {}
    for fund_type, gross in fund_totals.items():
        rate = TEILFREISTELLUNG_RATES[fund_type] if fund_type is not None else None
        taxable = gross * (1 - rate) if rate is not None else None
        fund_distributions[fund_type] = FundDistributionSummary(gross, rate, taxable)

    return DividendSummary(
        transactions=tagged,
        domestic_shares=domestic_shares,
        foreign_shares=foreign_shares,
        funds=funds,
        total_domestic_shares=_gross_total(domestic_shares),
        total_domestic_shares_with_tax=_gross_total(domestic_shares.filter(has_domestic_tax)),
        total_domestic_shares_unresolved=_gross_total(domestic_shares.filter(unresolved)),
        total_foreign_shares=_gross_total(foreign_shares),
        total_funds=_gross_total(funds),
        tax_summary=tax_summary,
        fund_distributions=fund_distributions,
    )


def _summarize_interest(interest: pl.DataFrame, rules: SecurityTaxRules) -> InterestSummary:
    classified, tax_summary = classify_embedded_withholding_taxes(interest, rules)
    return InterestSummary(transactions=classified, total=_gross_total(classified), tax_summary=tax_summary)


def _gross_total(transactions: pl.DataFrame) -> float:
    return float(transactions[columns.GROSS_AMOUNT_EUR].sum())
