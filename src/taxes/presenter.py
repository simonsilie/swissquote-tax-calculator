from __future__ import annotations

from dataclasses import dataclass

import polars as pl

from taxes import columns
from taxes.elster_forms import kap_inv_rows, kap_rows, line_label
from taxes.currency_conversion import sum_eur_amounts
from taxes.money import Amount
from taxes.reporting import format_amount, format_unclassified_withholding_tax_warning
from taxes.result import Result

DETAIL_COLUMNS: tuple[str, ...] = (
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
)
SALE_COLUMNS: tuple[str, ...] = (
    columns.DATE,
    columns.ISIN,
    columns.QUANTITY,
    columns.SALE_PROCEEDS_EUR,
    columns.ACQUISITION_COST_EUR,
    columns.GAIN_LOSS_EUR,
)


@dataclass(frozen=True)
class Metric:
    """A single labeled, pre-formatted figure."""

    label: str
    value: str


@dataclass(frozen=True)
class ResultsView:
    tax_year: int
    kap: tuple[Metric, ...]
    kap_inv: tuple[Metric, ...]
    breakdown: tuple[Metric, ...]
    country_breakdown: tuple[tuple[str, str], ...]
    notes: tuple[str, ...]
    unclassified_note: str | None


@dataclass(frozen=True)
class DetailTab:
    """One transaction table of the details expander."""

    title: str
    transactions: pl.DataFrame
    total: str | None


@dataclass(frozen=True)
class DetailsView:
    """View model for the transaction details expander."""

    tabs: tuple[DetailTab, ...]


def build_results_view(result: Result, *, round_amount: bool = False) -> ResultsView:
    def fmt(value: Amount) -> str:
        return format_amount(value, round_amount)

    dividends = result.dividends
    interest = result.interest
    breakdown = [
        Metric("Ausländische Dividenden", fmt(dividends.total_foreign_shares)),
        Metric("Ausländische Zinsen", fmt(interest.income_without_domestic_tax)),
        Metric("Realisierte Gewinne/Verluste aus Aktienverkäufen", fmt(result.stock_sales.total)),
        Metric("Investmentfonds-/ETF-Ausschüttungen", fmt(dividends.total_funds)),
    ]
    if dividends.income_with_domestic_tax:
        breakdown.append(Metric("Dividenden mit inländischem Steuerabzug", fmt(dividends.income_with_domestic_tax)))
    if interest.income_with_domestic_tax:
        breakdown.append(Metric("Zinsen mit inländischem Steuerabzug", fmt(interest.income_with_domestic_tax)))

    tax = result.withholding_tax_summary
    notes = []
    if result.has_withholding_tax_data:
        breakdown.extend(
            (
                Metric("Anrechenbare Quellensteuer auf Dividenden", fmt(dividends.tax_summary.foreign_creditable)),
                Metric("Anrechenbare Quellensteuer auf Zinsen", fmt(interest.tax_summary.foreign_creditable)),
                Metric("Summe deutsche Kapitalertragsteuer einschließlich Soli", fmt(tax.domestic)),
            )
        )
        if tax.foreign_excess:
            notes.append(f"Nicht anrechenbarer Steuerüberhang: {fmt(tax.foreign_excess)}")
        if tax.swiss_refundable:
            notes.append(f"Schweizer Verrechnungssteuer (separat über eF85 rückforderbar): {fmt(tax.swiss_refundable)}")

    return ResultsView(
        tax_year=result.tax_year,
        kap=tuple(Metric(line_label(line, label), fmt(amount)) for line, label, amount in kap_rows(result)),
        kap_inv=tuple(Metric(line_label(line, label), fmt(fund.gross)) for line, label, fund in kap_inv_rows(result)),
        breakdown=tuple(breakdown),
        country_breakdown=tuple((country, fmt(amount)) for country, amount in tax.foreign_creditable_by_country),
        notes=tuple(notes),
        unclassified_note=format_unclassified_withholding_tax_warning(tax.unclassified, round_amount),
    )


def _detail_tab(
    title: str,
    transactions: pl.DataFrame,
    columns: tuple[str, ...],
    sum_col: str | None,
    round_amount: bool,
) -> DetailTab:
    """Slice a transaction frame to the columns the UI can show."""
    sliced = transactions.select([column for column in columns if column in transactions.columns])
    total: str | None = None
    if sum_col is not None and not transactions.is_empty():
        total = f"Summe: {format_amount(sum_eur_amounts(transactions, sum_col), round_amount)}"
    return DetailTab(title=title, transactions=sliced, total=total)


def build_details_view(result: Result, *, round_amount: bool = False) -> DetailsView:
    """Map the transaction frames onto the four detail tabs."""
    return DetailsView(
        tabs=(
            _detail_tab(
                "Dividenden",
                result.dividends.transactions,
                DETAIL_COLUMNS,
                columns.GROSS_AMOUNT_EUR,
                round_amount,
            ),
            _detail_tab(
                "Zinsen",
                result.interest.transactions,
                DETAIL_COLUMNS,
                columns.GROSS_AMOUNT_EUR,
                round_amount,
            ),
            _detail_tab(
                "Quellensteuer-Buchungen",
                result.withholding_tax_transactions,
                DETAIL_COLUMNS,
                columns.NET_AMOUNT_EUR,
                round_amount,
            ),
            _detail_tab(
                "Aktienverkäufe",
                result.stock_sales.transactions,
                SALE_COLUMNS,
                None,
                round_amount,
            ),
        )
    )
