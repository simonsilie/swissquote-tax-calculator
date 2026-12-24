"""Typed results of a tax calculation run."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

import polars as pl

from taxes.money import Amount, ZERO
from taxes.withholding_tax import WithholdingTaxSummary


@dataclass(frozen=True)
class FundDistributionSummary:
    gross: Amount
    exemption_rate: float | None

    @property
    def taxable(self) -> Fraction | None:
        if self.exemption_rate is None:
            return None
        return Fraction(self.gross) * (1 - Fraction(str(self.exemption_rate)))


@dataclass(frozen=True)
class DividendSummary:
    """Dividend income grouped by the German tax form it is reported on.

    ``transactions`` holds every dividend of the tax year including the
    ``Formular`` and ``Fundart`` tag columns. ``domestic_shares`` includes all
    German share dividends. ``foreign_shares`` and ``funds`` hold the rows for
    Anlage KAP ausländisch and KAP-INV, respectively. ``tax_summary`` contains
    the withholding tax embedded in the dividend rows.
    """

    transactions: pl.DataFrame
    domestic_shares: pl.DataFrame
    foreign_shares: pl.DataFrame
    funds: pl.DataFrame
    total_domestic_shares: Amount
    total_foreign_shares: Amount
    tax_summary: WithholdingTaxSummary
    total_domestic_shares_with_tax: Amount = ZERO
    total_domestic_shares_unresolved: Amount = ZERO
    fund_distributions: dict[str | None, FundDistributionSummary] = field(default_factory=dict)
    other_income_with_domestic_tax: Amount = ZERO
    other_income_unresolved: Amount = ZERO

    @property
    def income_with_domestic_tax(self) -> Fraction:
        return Fraction(self.total_domestic_shares_with_tax) + Fraction(self.other_income_with_domestic_tax)

    @property
    def income_with_unresolved_tax(self) -> Fraction:
        return Fraction(self.total_domestic_shares_unresolved) + Fraction(self.other_income_unresolved)

    @property
    def total_funds(self) -> Fraction:
        return sum((Fraction(distribution.gross) for distribution in self.fund_distributions.values()), Fraction())

    @property
    def total_domestic_shares_without_tax(self) -> Fraction:
        return (
            Fraction(self.total_domestic_shares)
            - Fraction(self.total_domestic_shares_with_tax)
            - Fraction(self.total_domestic_shares_unresolved)
        )


@dataclass(frozen=True)
class InterestSummary:
    """Interest income of the tax year with its embedded withholding tax."""

    transactions: pl.DataFrame
    total: Amount
    tax_summary: WithholdingTaxSummary
    income_with_domestic_tax: Amount = ZERO

    @property
    def income_without_domestic_tax(self) -> Fraction:
        return Fraction(self.total) - Fraction(self.income_with_domestic_tax)


@dataclass(frozen=True)
class StockSalesSummary:
    """Realized stock sales (FIFO) of the tax year, split into gains and losses."""

    transactions: pl.DataFrame
    gains: Decimal
    losses: Decimal

    @property
    def total(self) -> Decimal:
        return self.gains + self.losses


@dataclass(frozen=True)
class UnclassifiedWithholdingTaxWarning:
    amount: Amount


@dataclass(frozen=True)
class Result:
    """Outcome of ``calculate_taxes`` for a single tax year.

    Income categories are grouped into dedicated summaries; standalone
    withholding-tax bookings stay on the result because they belong to no
    income category.
    """

    tax_year: int
    df: pl.DataFrame
    tax_year_df: pl.DataFrame
    dividends: DividendSummary
    interest: InterestSummary
    stock_sales: StockSalesSummary
    withholding_tax_transactions: pl.DataFrame
    standalone_tax_summary: WithholdingTaxSummary

    @property
    def withholding_tax_summary(self) -> WithholdingTaxSummary:
        return self.dividends.tax_summary + self.interest.tax_summary + self.standalone_tax_summary

    @property
    def income_with_domestic_tax(self) -> Fraction:
        return self.dividends.income_with_domestic_tax + Fraction(self.interest.income_with_domestic_tax)

    @property
    def foreign_capital_income(self) -> Fraction:
        return (
            Fraction(self.dividends.total_foreign_shares)
            + self.interest.income_without_domestic_tax
            + Fraction(self.stock_sales.total)
        )

    @property
    def unclassified_withholding_tax_warning(self) -> UnclassifiedWithholdingTaxWarning | None:
        amount = self.withholding_tax_summary.unclassified
        return UnclassifiedWithholdingTaxWarning(amount) if amount else None
