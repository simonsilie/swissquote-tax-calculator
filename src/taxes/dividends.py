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
    has_embedded_domestic_tax,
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
            .filter(domestic & (pl.col(columns.WITHHOLDING_TAX) < 0))
            .select("_row", *booking_columns, pl.col(columns.WITHHOLDING_TAX).alias(columns.NET_AMOUNT))
        )
        bookings = pl.concat([bookings, embedded], how="vertical_relaxed")

    charges: dict[tuple[str, str], dict[Decimal, list[tuple[date, int]]]] = defaultdict(lambda: defaultdict(list))
    refunds: dict[tuple[str, str], list[tuple[date, int, Decimal]]] = defaultdict(list)
    reversed_rows: list[int] = []
    # Pair equal amounts in their booking currency before using either EUR tax amount.
    bookings = bookings.sort(columns.DATE, columns.NET_AMOUNT).with_columns(pl.col(columns.DATE).dt.date())
    for row, isin, currency, day, amount in bookings.iter_rows():
        if not isin:
            continue
        security = (isin.upper(), currency)
        security_charges = charges[security]
        candidates = security_charges[abs(amount)]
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
        elif amount > 0:
            credits = refunds[security]
            credits.append((day, row, amount))
            # A split refund must match exactly one charge that precedes its installments.
            matches = [
                (charge, charge_day, charge_row)
                for charge, charge_rows in security_charges.items()
                for charge_day, charge_row in charge_rows
                if sum(credit for credit_day, _, credit in credits if credit_day >= charge_day) == charge
            ]
            if len(matches) == 1:
                charge, charge_day, charge_row = matches[0]
                security_charges[charge].remove((charge_day, charge_row))
                reversed_rows.extend(
                    [charge_row, *(credit_row for credit_day, credit_row, _ in credits if credit_day >= charge_day)]
                )
                refunds[security] = [credit for credit in credits if credit[0] < charge_day]
    return reversed_rows


def _summarize_dividends(
    dividends: pl.DataFrame, standalone_taxes: pl.DataFrame, tax_summary: WithholdingTaxSummary, rules: SecurityTaxRules
) -> DividendSummary:
    tagged = tag_dividend_forms(dividends, rules)
    form = pl.col(columns.FORM)
    capital_gains_tax = pl.col(columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR)
    has_domestic_tax = has_embedded_domestic_tax(tagged)
    unresolved = pl.lit(False)
    if columns.ISIN in tagged.columns and not standalone_taxes.is_empty():
        isin = pl.col(columns.ISIN).cast(pl.String).str.to_uppercase()
        date = pl.col(columns.DATE).dt.date()
        payment = pl.struct(isin, date)
        dividend_dates = (
            tagged.select(isin, date).group_by(columns.ISIN).agg(pl.col(columns.DATE).unique().alias("_dividend_dates"))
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
        credits = balances.filter(cash_flow > 0)
        unassigned_charges = balances.filter(pl.col(columns.DATE).is_null() & (cash_flow < 0))
        ambiguous_charge = isin.is_in(unassigned_charges[columns.ISIN].implode()) | (
            has_charge & (pl.len().over(isin, date) > 1)
        )
        possible_reversal = pl.lit(False)
        if columns.WITHHOLDING_TAX in tagged.columns:
            tax = pl.col(columns.WITHHOLDING_TAX)
            refund = pl.col(columns.NET_AMOUNT)
            security = [columns.ISIN, columns.CURRENCY]
            refunds = standalone_taxes.filter(capital_gains_tax < 0).select(
                isin, columns.CURRENCY, date.alias("_refund_date"), refund
            )
            # Even assigning every eligible refund to one dividend may leave part of its withholding intact.
            candidates = (
                tagged.with_row_index("_row")
                .filter(has_domestic_tax & (tax < 0))
                .select("_row", isin, columns.CURRENCY, date, tax)
                .join(refunds, on=security)
                .filter(pl.col("_refund_date") >= pl.col(columns.DATE))
                .group_by("_row")
                .agg(refund.sum(), tax.first())
                .filter(refund >= -tax)["_row"]
            )
            possible_reversal = pl.int_range(pl.len(), dtype=pl.get_index_type()).is_in(candidates.implode())
        unresolved = possible_reversal | (
            (isin.is_in(credits[columns.ISIN].implode()) | ambiguous_charge) & ~has_domestic_tax
        )
        has_domestic_tax |= has_charge & ~unresolved

    fund_type = pl.col(columns.FUND_TYPE)
    unresolved |= has_domestic_tax & (form == FUND_FORM) & fund_type.is_null()
    has_domestic_tax &= ~unresolved

    domestic_shares = tagged.filter(form == DOMESTIC_SHARE_FORM)
    foreign_shares = tagged.filter((form == FOREIGN_SHARE_FORM) & ~has_domestic_tax & ~unresolved)
    funds = tagged.filter((form == FUND_FORM) & ~has_domestic_tax & ~unresolved)

    other_taxed = tagged.filter(has_domestic_tax & (form != DOMESTIC_SHARE_FORM))
    other_taxed_income = _gross_total(other_taxed.filter(form == FOREIGN_SHARE_FORM))
    for (kind,), distributions in other_taxed.filter(form == FUND_FORM).group_by(columns.FUND_TYPE):
        taxable = FundDistributionSummary(_gross_total(distributions), TEILFREISTELLUNG_RATES[kind]).taxable
        assert taxable is not None
        other_taxed_income += taxable

    fund_distributions = {}
    for (fund_type,), distributions in funds.group_by(columns.FUND_TYPE):
        gross = _gross_total(distributions)
        rate = TEILFREISTELLUNG_RATES[fund_type] if fund_type is not None else None
        fund_distributions[fund_type] = FundDistributionSummary(gross, rate)

    return DividendSummary(
        transactions=tagged.with_columns(
            pl.when(unresolved)
            .then(pl.lit("Steuerzuordnung ungeklärt"))
            .when(has_domestic_tax)
            .then(pl.lit("Anlage KAP mit inländischem Steuerabzug"))
            .otherwise(form)
            .alias(columns.FORM)
        ),
        domestic_shares=domestic_shares,
        foreign_shares=foreign_shares,
        funds=funds,
        total_domestic_shares=_gross_total(domestic_shares),
        total_domestic_shares_with_tax=_gross_total(domestic_shares.filter(has_domestic_tax)),
        total_domestic_shares_unresolved=_gross_total(domestic_shares.filter(unresolved)),
        total_foreign_shares=_gross_total(foreign_shares),
        tax_summary=tax_summary,
        fund_distributions=fund_distributions,
        other_income_with_domestic_tax=other_taxed_income,
        other_income_unresolved=_gross_total(tagged.filter((form != DOMESTIC_SHARE_FORM) & unresolved)),
    )


def _gross_total(transactions: pl.DataFrame) -> Fraction:
    return sum_eur_amounts(transactions, columns.GROSS_AMOUNT_EUR)
