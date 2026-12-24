"""Presentation layer for the Streamlit app.

Converts a tax calculation :class:`~taxes.result.Result` into plain-data
view models and wraps the calculation and ELSTER export behind thin
functions. The app imports only this module, which keeps Streamlit
decoupled from the business logic and the UI logic unit-testable
without Streamlit.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import polars as pl

from taxes import columns
from taxes.elster_export import export_elster_mapping
from taxes.elster_forms import KAP_LINES, line_label
from taxes.currency_conversion import sum_eur_amounts
from taxes.money import Amount
from taxes.reporting import format_amount, format_unclassified_withholding_tax_warning
from taxes.result import Result
from taxes.service import TaxConfig, calculate_taxes

__all__ = [
    "DetailTab",
    "DetailsView",
    "Metric",
    "Result",
    "ResultsView",
    "WithholdingTaxView",
    "build_details_view",
    "build_results_view",
    "calculate",
    "export_summary",
    "summary_downloads",
]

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
class WithholdingTaxView:
    """Withholding-tax sections 3 and 4 of the results summary."""

    creditable_metric: Metric
    country_breakdown: tuple[tuple[str, str], ...]
    split_metrics: tuple[Metric, ...]
    excess_note: str | None
    swiss_refund_note: str | None
    credit_metrics: tuple[Metric, ...]
    unclassified_note: str | None


@dataclass(frozen=True)
class ResultsView:
    """View model for the results summary page."""

    tax_year: int
    dividend_metrics: tuple[Metric, ...]
    interest_metric: Metric
    foreign_income_metric: Metric
    withholding_tax: WithholdingTaxView | None
    stock_metrics: tuple[Metric, ...]
    domestic_interest_metric: Metric | None = None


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


def calculate(csv_file: Path, tax_year: int | None = None) -> Result:
    """Run the tax calculation with the options the app collects."""
    config = TaxConfig(csv_file=csv_file, tax_year=tax_year)
    return calculate_taxes(config)


def build_results_view(result: Result, *, round_amount: bool = False) -> ResultsView:
    """Map a calculation result onto the five summary sections."""

    def fmt(value: Amount) -> str:
        return format_amount(value, round_amount)

    kap = KAP_LINES.get(result.tax_year)
    withholding_tax: WithholdingTaxView | None = None
    if columns.WITHHOLDING_TAX_EUR in result.df.columns or not result.withholding_tax_transactions.is_empty():
        summary = result.withholding_tax_summary
        withholding_tax = WithholdingTaxView(
            creditable_metric=Metric(
                line_label(kap.foreign_tax if kap else None, "Anrechenbare ausländische Quellensteuer"),
                fmt(summary.foreign_creditable),
            ),
            country_breakdown=tuple(
                (country, fmt(amount)) for country, amount in summary.foreign_creditable_by_country
            ),
            split_metrics=(
                Metric("Davon Dividenden", fmt(result.dividends.tax_summary.foreign_creditable)),
                Metric("Davon Zinsen", fmt(result.interest.tax_summary.foreign_creditable)),
            ),
            excess_note=(
                f"Nicht anrechenbarer Steuerüberhang: {fmt(summary.foreign_excess)}" if summary.foreign_excess else None
            ),
            swiss_refund_note=(
                f"Schweizer Verrechnungssteuer (separat rückforderbar): {fmt(summary.swiss_refundable)}"
                if summary.swiss_refundable
                else None
            ),
            credit_metrics=(
                Metric(
                    line_label(kap.capital_gains_tax if kap else None, "Kapitalertragsteuer"),
                    fmt(summary.domestic_capital_gains_tax),
                ),
                Metric(
                    line_label(kap.solidarity_surcharge if kap else None, "Soli"),
                    fmt(summary.domestic_solidarity_surcharge),
                ),
                Metric("Summe dt. KapSt + Soli", fmt(summary.domestic)),
            ),
            unclassified_note=format_unclassified_withholding_tax_warning(
                result.unclassified_withholding_tax_warning, round_amount
            ),
        )

    dividend_metrics = [
        Metric(
            line_label(kap.domestic_income if kap else None, "Inländisch ohne Steuerabzug"),
            fmt(result.dividends.total_domestic_shares_without_tax),
        ),
    ]
    if result.dividends.income_with_domestic_tax:
        dividend_metrics.append(
            Metric(
                line_label(kap.income_with_domestic_tax if kap else None, "Mit inländischem Steuerabzug"),
                fmt(result.dividends.income_with_domestic_tax),
            ),
        )
    if result.dividends.income_with_unresolved_tax:
        dividend_metrics.append(
            Metric(
                "Dividenden mit ungeklärter Steuerzuordnung",
                fmt(result.dividends.income_with_unresolved_tax),
            ),
        )
    dividend_metrics.extend(
        [
            Metric("Ausländische Dividenden", fmt(result.dividends.total_foreign_shares)),
            Metric("Anlage KAP-INV - Fonds/ETFs", fmt(result.dividends.total_funds)),
        ]
    )

    return ResultsView(
        tax_year=result.tax_year,
        dividend_metrics=tuple(dividend_metrics),
        interest_metric=Metric("Ausländische Zinsen", fmt(result.interest.income_without_domestic_tax)),
        domestic_interest_metric=(
            Metric(
                line_label(kap.income_with_domestic_tax if kap else None, "Zinsen mit inländischem Steuerabzug"),
                fmt(result.interest.income_with_domestic_tax),
            )
            if result.interest.income_with_domestic_tax
            else None
        ),
        foreign_income_metric=Metric(
            line_label(kap.foreign_income if kap else None, "Ausländische Kapitalerträge"),
            fmt(result.foreign_capital_income),
        ),
        withholding_tax=withholding_tax,
        stock_metrics=(
            Metric(line_label(kap.stock_gains if kap else None, "Aktiengewinne"), fmt(result.stock_sales.gains)),
            Metric(
                line_label(kap.stock_losses if kap else None, "Aktienverluste"), fmt(abs(result.stock_sales.losses))
            ),
            Metric("Summe", fmt(result.stock_sales.total)),
        ),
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


def export_summary(
    result: Result,
    output_dir: Path,
    *,
    round_amount: bool = False,
    pdf_renderer: Callable[[str, Path], None] | None = None,
) -> Path:
    """Generate the ELSTER mapping files."""
    return export_elster_mapping(output_dir, result, round_amount=round_amount, pdf_renderer=pdf_renderer)


def summary_downloads(
    result: Result, *, round_amount: bool = False, pdf_renderer: Callable[[str, Path], None] | None = None
) -> tuple[bytes, bytes]:
    with TemporaryDirectory() as directory:
        md_path = export_summary(result, Path(directory), round_amount=round_amount, pdf_renderer=pdf_renderer)
        return md_path.read_bytes(), md_path.with_suffix(".pdf").read_bytes()
