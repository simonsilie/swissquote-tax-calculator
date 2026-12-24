"""Typed results of a tax calculation run."""

from __future__ import annotations

from dataclasses import dataclass, field

import polars as pl

from taxes.withholding_tax import WithholdingTaxSummary


@dataclass(frozen=True)
class FundDistributionSummary:
    gross: float
    exemption_rate: float | None
    taxable: float | None


@dataclass(frozen=True)
class DividendSummary:
    """Dividend income grouped by the German tax form it is reported on.

    ``transactions`` holds every dividend of the tax year including the
    ``Formular`` and ``Fundart`` tag columns. The three frames split it by
    form: domestic shares (Anlage KAP inländisch), foreign shares (Anlage
    KAP ausländisch), and funds/ETFs (Anlage KAP-INV). ``tax_summary``
    contains the withholding tax embedded in the dividend rows.
    """

    transactions: pl.DataFrame
    domestic_shares: pl.DataFrame
    foreign_shares: pl.DataFrame
    funds: pl.DataFrame
    total_domestic_shares: float
    total_foreign_shares: float
    total_funds: float
    tax_summary: WithholdingTaxSummary
    total_domestic_shares_with_tax: float = 0.0
    total_domestic_shares_unresolved: float = 0.0
    fund_distributions: dict[str | None, FundDistributionSummary] = field(default_factory=dict)

    @property
    def total_domestic_shares_without_tax(self) -> float:
        return self.total_domestic_shares - self.total_domestic_shares_with_tax - self.total_domestic_shares_unresolved


@dataclass(frozen=True)
class InterestSummary:
    """Interest income of the tax year with its embedded withholding tax."""

    transactions: pl.DataFrame
    total: float
    tax_summary: WithholdingTaxSummary


@dataclass(frozen=True)
class StockSalesSummary:
    """Realized stock sales (FIFO) of the tax year, split into gains and losses."""

    transactions: pl.DataFrame
    total: float
    gains: float
    losses: float


@dataclass(frozen=True)
class UnclassifiedWithholdingTaxWarning:
    amount: float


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
    withholding_tax_summary: WithholdingTaxSummary

    @property
    def foreign_capital_income(self) -> float:
        return self.dividends.total_foreign_shares + self.interest.total + self.stock_sales.total

    @property
    def unclassified_withholding_tax_warning(self) -> UnclassifiedWithholdingTaxWarning | None:
        amount = self.withholding_tax_summary.unclassified
        return UnclassifiedWithholdingTaxWarning(amount) if amount else None
