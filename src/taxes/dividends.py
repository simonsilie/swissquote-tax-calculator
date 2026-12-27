from collections import defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import NamedTuple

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

    embedded_rows, standalone_rows = _domestic_tax_reversal_rows(dividends, standalone_taxes)
    dividends, dividend_tax_summary = _apply_reversals(dividends, dividend_tax_summary, embedded_rows, embedded=True)
    standalone_taxes, standalone_tax_summary = _apply_reversals(
        standalone_taxes, standalone_tax_summary, standalone_rows, embedded=False
    )
    tagged = _assign_domestic_tax(tag_dividend_forms(dividends, rules), standalone_taxes)
    return _summarize_dividends(tagged, dividend_tax_summary), standalone_taxes, standalone_tax_summary


def _apply_reversals(
    frame: pl.DataFrame, summary: WithholdingTaxSummary, rows: list[int], *, embedded: bool
) -> tuple[pl.DataFrame, WithholdingTaxSummary]:
    if not rows:
        return frame, summary
    reversed_tax = pl.int_range(pl.len()).is_in(rows)
    summary = summary.with_domestic_amounts(frame.filter(~reversed_tax), embedded=embedded)
    return frame.with_columns(
        pl.when(reversed_tax).then(0).otherwise(pl.col(column)).alias(column)
        for column in (columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR, columns.SOLIDARITY_SURCHARGE_EUR)
    ), summary


class _Charge(NamedTuple):
    day: date
    row: int
    embedded: bool


def _domestic_tax_reversal_rows(dividends: pl.DataFrame, standalone: pl.DataFrame) -> tuple[list[int], list[int]]:
    if standalone.is_empty() or columns.ISIN not in standalone.columns:
        return [], []

    booking_columns = columns.ISIN, columns.CURRENCY, columns.DATE
    domestic = pl.col(columns.TAX_TREATMENT) == "domestic"
    bookings = (
        standalone.with_row_index("_row")
        .filter(domestic)
        .select("_row", *booking_columns, columns.NET_AMOUNT, pl.lit(False).alias("_embedded"))
    )
    if bookings.filter(pl.col(columns.NET_AMOUNT) > 0).is_empty():
        return [], []

    if columns.WITHHOLDING_TAX in dividends.columns:
        embedded = (
            dividends.with_row_index("_row")
            .filter(domestic & (pl.col(columns.WITHHOLDING_TAX) < 0))
            .select(
                "_row",
                *booking_columns,
                pl.col(columns.WITHHOLDING_TAX).alias(columns.NET_AMOUNT),
                pl.lit(True).alias("_embedded"),
            )
        )
        bookings = pl.concat([bookings, embedded], how="vertical_relaxed")

    embedded_rows: list[int] = []
    standalone_rows: list[int] = []
    # Match in booking currency before conversion at potentially different daily rates.
    bookings = bookings.sort(columns.DATE, columns.NET_AMOUNT).with_columns(pl.col(columns.DATE).dt.date())
    for (isin, _), group in bookings.group_by(columns.ISIN, columns.CURRENCY):
        if not isin:
            continue
        charges: dict[Decimal, list[_Charge]] = defaultdict(list)
        credits: list[tuple[date, int, Decimal]] = []
        for row, _, _, day, amount, embedded_tax in group.iter_rows():
            if amount < 0:
                charges[-amount].append(_Charge(day, row, embedded_tax))
                continue
            if not amount:
                continue
            candidates = charges.get(amount)
            if candidates and (candidates[-1].day == day or candidates[0].day == candidates[-1].day):
                same_day = [c for c in candidates if c.day == candidates[-1].day]
                # Only standalone charges on the same day are interchangeable.
                if len(same_day) > 1 and any(c.embedded for c in same_day):
                    continue
                charge = candidates.pop()
                standalone_rows.append(row)
            else:
                credits.append((day, row, amount))
                matches = [
                    (value, candidate)
                    for value, pending in charges.items()
                    for candidate in pending
                    if sum(credit for booked, _, credit in credits if booked >= candidate.day) == value
                ]
                if len(matches) != 1:
                    continue
                value, charge = matches[0]
                charges[value].remove(charge)
                standalone_rows.extend(index for booked, index, _ in credits if booked >= charge.day)
                credits = [credit for credit in credits if credit[0] < charge.day]
            (embedded_rows if charge.embedded else standalone_rows).append(charge.row)
    return embedded_rows, standalone_rows


def _possible_reversal(tagged: pl.DataFrame, standalone_taxes: pl.DataFrame) -> pl.Expr:
    if columns.WITHHOLDING_TAX not in tagged.columns:
        return pl.lit(False)
    date = pl.col(columns.DATE).dt.date()
    tax = pl.col(columns.WITHHOLDING_TAX)
    refund = pl.col(columns.NET_AMOUNT)
    security = [columns.ISIN, columns.CURRENCY]
    refunds = standalone_taxes.filter(pl.col(columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR) < 0).select(
        columns.ISIN, columns.CURRENCY, date.alias("_refund_date"), refund
    )
    # Even assigning every eligible refund to one dividend may leave part of its withholding intact.
    candidates = (
        tagged.with_row_index("_row")
        .filter(has_embedded_domestic_tax(tagged) & (tax < 0))
        .select("_row", columns.ISIN, columns.CURRENCY, date, tax)
        .join(refunds, on=security)
        .filter(pl.col("_refund_date") >= pl.col(columns.DATE))
        .group_by("_row")
        .agg(refund.sum(), tax.first())
        .filter(refund >= -tax)["_row"]
    )
    return pl.int_range(pl.len(), dtype=pl.get_index_type()).is_in(candidates.implode())


def _assign_domestic_tax(tagged: pl.DataFrame, standalone_taxes: pl.DataFrame) -> pl.DataFrame:
    form = pl.col(columns.FORM)
    capital_gains_tax = pl.col(columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR)
    has_domestic_tax = has_embedded_domestic_tax(tagged)
    unresolved = pl.lit(False)
    if columns.ISIN in tagged.columns and not standalone_taxes.is_empty():
        isin = pl.col(columns.ISIN)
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
        unresolved = _possible_reversal(tagged, standalone_taxes) | (
            (isin.is_in(credits[columns.ISIN].implode()) | ambiguous_charge) & ~has_domestic_tax
        )
        has_domestic_tax |= has_charge & ~unresolved

    fund_type = pl.col(columns.FUND_TYPE)
    unresolved |= has_domestic_tax & (form == FUND_FORM) & fund_type.is_null()
    return tagged.with_columns(_taxed=has_domestic_tax & ~unresolved, _unresolved=unresolved)


def _summarize_dividends(tagged: pl.DataFrame, tax_summary: WithholdingTaxSummary) -> DividendSummary:
    form = pl.col(columns.FORM)
    has_domestic_tax = pl.col("_taxed")
    unresolved = pl.col("_unresolved")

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
        ).drop("_taxed", "_unresolved"),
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
