from dataclasses import dataclass
from pathlib import Path

import polars as pl
from loguru import logger

from taxes import transactions as tx
from taxes.currency_conversion import apply_fx_rates_daily
from taxes.fx_rates import DailyFXRateFetcher, FXRateFetcher
from taxes.result import DividendSummary, InterestSummary, Result, StockSalesSummary
from taxes.stock_sales import calculate_realized_stock_results
from taxes.transactions import detect_tax_year, load_csv, validate_data
from taxes.withholding_tax import (
    FUND_FORM,
    DOMESTIC_SHARE_FORM,
    FOREIGN_SHARE_FORM,
    WithholdingTaxSummary,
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
    tax_year = config.tax_year
    withholding_tax_rules_path = config.withholding_tax_rules_path
    if withholding_tax_rules_path is None and DEFAULT_WITHHOLDING_TAX_RULES_FILE.is_file():
        withholding_tax_rules_path = DEFAULT_WITHHOLDING_TAX_RULES_FILE

    try:
        withholding_tax_rules = load_security_tax_rules(withholding_tax_rules_path)
    except ValueError as error:
        raise ValueError(f"Fehler beim Laden der Quellensteuer-Regeln: {error}") from error

    df = load_csv(config.csv_file)

    required_cols: list[str] = [tx.COL_TYPE, tx.COL_CURRENCY, tx.COL_AMOUNT]
    missing: list[str] = [c for c in required_cols if c not in df.columns]
    if missing:
        raise ValueError(f"Fehler: Fehlende Spalten in CSV: {missing}")

    resolved_tax_year: int = detect_tax_year(df, tx.COL_DATE, tax_year)
    validate_data(df, tx.COL_AMOUNT, tx.COL_CURRENCY, tx.COL_TYPE)

    fetcher = config.fx_fetcher if config.fx_fetcher is not None else DailyFXRateFetcher()

    logger.info(f"=== AUSWERTUNG FÜR STEUERJAHR {resolved_tax_year} ===")
    df = apply_fx_rates_daily(df, fetcher, tx.COL_DATE, tx.COL_CURRENCY, tx.COL_AMOUNT, tx.COL_EUR)

    if tx.COL_WITHHOLDING_TAX in df.columns:
        df = apply_fx_rates_daily(
            df,
            fetcher,
            tx.COL_DATE,
            tx.COL_CURRENCY,
            tx.COL_WITHHOLDING_TAX,
            tx.COL_WITHHOLDING_TAX_EUR,
        )

    if tx.COL_WITHHOLDING_TAX_EUR in df.columns:
        df = df.with_columns(
            (pl.col(tx.COL_EUR) + pl.col(tx.COL_WITHHOLDING_TAX_EUR).abs().fill_null(0.0)).alias(tx.COL_GROSS_EUR)
        )
    else:
        df = df.with_columns(pl.col(tx.COL_EUR).alias(tx.COL_GROSS_EUR))

    tax_year_df = df.filter(pl.col(tx.COL_DATE).dt.year() == resolved_tax_year)
    dividends: pl.DataFrame = tax_year_df.filter(pl.col(tx.COL_TYPE).is_in(DIVIDEND_TYPES))
    interest: pl.DataFrame = tax_year_df.filter(pl.col(tx.COL_TYPE).is_in(INTEREST_TYPES))
    withholding_tax_transactions: pl.DataFrame = tax_year_df.filter(pl.col(tx.COL_TYPE).is_in(WITHHOLDING_TAX_TYPES))

    # Sales of securities explicitly flagged ``instrument = "fund"`` need
    # fund-specific treatment (Anlage KAP-INV, Teilfreistellung); reporting
    # them as ordinary Aktiengewinne would be wrong, so they are rejected.
    if tx.COL_ISIN in df.columns:
        sales = df.filter(pl.col(tx.COL_TYPE).is_in(SALE_TYPES))
        if not sales.is_empty():
            fund_sale_isins = (
                withholding_tax_rules.get_rules_for_isins(sales[tx.COL_ISIN])
                .filter(pl.col("instrument") == "fund")
                .get_column("isin")
                .unique()
                .drop_nulls()
                .sort()
                .to_list()
            )
        else:
            fund_sale_isins = []
    else:
        fund_sale_isins = []
    if fund_sale_isins:
        raise ValueError(
            'Verkäufe von Investmentfonds/ETFs (instrument = "fund") werden nicht unterstützt: '
            + ", ".join(fund_sale_isins)
            + ". Realisierte Fondsgewinne müssen separat ermittelt werden."
        )

    try:
        stock_sales = calculate_realized_stock_results(
            df,
            PURCHASE_TYPES,
            SALE_TYPES,
            tx.COL_DATE,
            tx.COL_TYPE,
            tx.COL_ISIN,
            tx.COL_QUANTITY,
            tx.COL_EUR,
        ).filter(pl.col(tx.COL_DATE).dt.year() == resolved_tax_year)
    except ValueError as error:
        raise ValueError(f"Fehler: {error}") from error

    total_interest: float = float(interest[tx.COL_GROSS_EUR].sum())
    total_stock_sales: float = float(stock_sales["Gewinn_Verlust_EUR"].sum())
    dividend_tax_summary = WithholdingTaxSummary()
    interest_tax_summary = WithholdingTaxSummary()
    standalone_tax_summary = WithholdingTaxSummary()
    if tx.COL_WITHHOLDING_TAX_EUR in df.columns:
        dividends, dividend_tax_summary = classify_embedded_withholding_taxes(
            dividends,
            withholding_tax_rules,
            tx.COL_ISIN,
            tx.COL_EUR,
            tx.COL_WITHHOLDING_TAX_EUR,
        )
        interest, interest_tax_summary = classify_embedded_withholding_taxes(
            interest,
            withholding_tax_rules,
            tx.COL_ISIN,
            tx.COL_EUR,
            tx.COL_WITHHOLDING_TAX_EUR,
        )
    withholding_tax_transactions, standalone_tax_summary = classify_standalone_withholding_taxes(
        withholding_tax_transactions,
        withholding_tax_rules,
        tx.COL_ISIN,
        tx.COL_EUR,
    )
    combined_withholding_tax_summary = dividend_tax_summary + interest_tax_summary + standalone_tax_summary

    dividends = tag_dividend_forms(dividends, withholding_tax_rules, tx.COL_ISIN)
    domestic_share_dividends = dividends.filter(pl.col("Formular") == DOMESTIC_SHARE_FORM)
    foreign_share_dividends = dividends.filter(pl.col("Formular") == FOREIGN_SHARE_FORM)
    fund_dividends = dividends.filter(pl.col("Formular") == FUND_FORM)
    total_domestic_share_dividends: float = float(domestic_share_dividends[tx.COL_GROSS_EUR].sum())
    total_foreign_share_dividends: float = float(foreign_share_dividends[tx.COL_GROSS_EUR].sum())
    total_fund_dividends: float = float(fund_dividends[tx.COL_GROSS_EUR].sum())

    stock_gains = float(stock_sales.filter(pl.col("Gewinn_Verlust_EUR") > 0)["Gewinn_Verlust_EUR"].sum())
    stock_losses = float(stock_sales.filter(pl.col("Gewinn_Verlust_EUR") < 0)["Gewinn_Verlust_EUR"].sum())

    return Result(
        tax_year=resolved_tax_year,
        config=config,
        df=df,
        tax_year_df=tax_year_df,
        dividends=DividendSummary(
            transactions=dividends,
            domestic_shares=domestic_share_dividends,
            foreign_shares=foreign_share_dividends,
            funds=fund_dividends,
            total_domestic_shares=total_domestic_share_dividends,
            total_foreign_shares=total_foreign_share_dividends,
            total_funds=total_fund_dividends,
            tax_summary=dividend_tax_summary,
        ),
        interest=InterestSummary(
            transactions=interest,
            total=total_interest,
            tax_summary=interest_tax_summary,
        ),
        stock_sales=StockSalesSummary(
            transactions=stock_sales,
            total=total_stock_sales,
            gains=stock_gains,
            losses=stock_losses,
        ),
        withholding_tax_transactions=withholding_tax_transactions,
        standalone_tax_summary=standalone_tax_summary,
        withholding_tax_summary=combined_withholding_tax_summary,
    )
