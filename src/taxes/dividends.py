from collections import defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction

import polars as pl

from taxes import columns
from taxes.currency_conversion import add_gross_income, sum_eur_amounts
from taxes.result import DividendSummary, FundDistributionSummary
from taxes.tax_rules import TEILFREISTELLUNG_RATES, SecurityTaxRules
from taxes.withholding_tax import (
    DOMESTIC_SHARE_FORM,
    FOREIGN_SHARE_FORM,
    FUND_FORM,
    WithholdingTaxSummary,
    classify_embedded_withholding_taxes,
    classify_standalone_withholding_taxes,
    tag_dividend_forms,
)


def evaluate_dividends(
    dividends: pl.DataFrame, standalone_taxes: pl.DataFrame, rules: SecurityTaxRules
) -> tuple[DividendSummary, pl.DataFrame, WithholdingTaxSummary]:
    """Classify dividend and standalone taxes, net reversals and assign the remaining charges."""
    standalone_taxes, standalone_tax_summary = classify_standalone_withholding_taxes(standalone_taxes, rules)
    dividends, dividend_tax_summary = classify_embedded_withholding_taxes(dividends, rules)
    dividends = add_gross_income(dividends)

    reversed_rows = _domestic_tax_reversal_rows(dividends, standalone_taxes)
    if reversed_rows:
        net_tax = [
            pl.when(pl.col("_row").is_in(reversed_rows)).then(0).otherwise(pl.col(column)).alias(column)
            for column in (columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR, columns.SOLIDARITY_SURCHARGE_EUR)
        ]
        if any(row < dividends.height for row in reversed_rows):
            dividends = dividends.with_row_index("_row")
            dividend_tax_summary = dividend_tax_summary.with_domestic_amounts(
                dividends.filter(~pl.col("_row").is_in(reversed_rows)), embedded=True
            )
            dividends = dividends.with_columns(net_tax).drop("_row")
        standalone_taxes = standalone_taxes.with_row_index("_row", offset=dividends.height)
        standalone_tax_summary = standalone_tax_summary.with_domestic_amounts(
            standalone_taxes.filter(~pl.col("_row").is_in(reversed_rows)), embedded=False
        )
        standalone_taxes = standalone_taxes.with_columns(net_tax).drop("_row")

    return (
        _summarize_dividends(dividends, standalone_taxes, dividend_tax_summary, rules),
        standalone_taxes,
        standalone_tax_summary,
    )


def _domestic_tax_reversal_rows(dividends: pl.DataFrame, standalone: pl.DataFrame) -> list[int]:
    if standalone.is_empty() or columns.ISIN not in standalone.columns:
        return []

    booking_columns = columns.ISIN, columns.CURRENCY, columns.DATE
    domestic = pl.col(columns.TAX_TREATMENT) == "domestic"
    bookings = (
        standalone.with_row_index("_row", offset=dividends.height)
        .filter(domestic)
        .select("_row", *booking_columns, columns.NET_AMOUNT)
    )
    if bookings.filter(pl.col(columns.NET_AMOUNT) > 0).is_empty():
        return []

    if columns.WITHHOLDING_TAX in dividends.columns:
        embedded = (
            dividends.with_row_index("_row")
            .filter(domestic)
            .select("_row", *booking_columns, (-pl.col(columns.WITHHOLDING_TAX).abs()).alias(columns.NET_AMOUNT))
        )
        bookings = pl.concat([bookings, embedded], how="vertical_relaxed")

    charges: dict[tuple[str, str, Decimal], list[tuple[date, int]]] = defaultdict(list)
    reversed_rows: list[int] = []
    # Pair equal amounts in their booking currency before using either EUR tax amount.
    bookings = bookings.sort(columns.DATE, columns.NET_AMOUNT).with_columns(pl.col(columns.DATE).dt.date())
    for row, isin, currency, day, amount in bookings.iter_rows():
        key = (isin.upper(), currency, abs(amount))
        candidates = charges[key]
        if amount < 0:
            candidates.append((day, row))
        elif candidates and (candidates[-1][0] == day or candidates[0][0] == candidates[-1][0]):
            charge_day = candidates[-1][0]
            same_day_rows = [charge_row for booked_day, charge_row in candidates if booked_day == charge_day]
            # Same-day standalone charges share the same FX rate and dividend candidates.
            if len(same_day_rows) > 1 and min(same_day_rows) < dividends.height:
                continue
            _, charge_row = candidates.pop()
            reversed_rows.extend((row, charge_row))
    return reversed_rows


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

    fund_distributions = {}
    for (fund_type,), distributions in funds.group_by(columns.FUND_TYPE):
        gross = _gross_total(distributions)
        rate = TEILFREISTELLUNG_RATES[fund_type] if fund_type is not None else None
        taxable = gross * (1 - Fraction(str(rate))) if rate is not None else None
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


def _gross_total(transactions: pl.DataFrame) -> Fraction:
    return sum_eur_amounts(transactions, columns.GROSS_AMOUNT_EUR)
