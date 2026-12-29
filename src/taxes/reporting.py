from fractions import Fraction
from pathlib import Path

import polars as pl

from taxes import columns
from taxes.currency_conversion import FX_RATE
from taxes.money import Amount
from taxes.result import Result


def format_amount(value: Amount, round_amount: bool) -> str:
    """Format a Euro amount using half-even rounding to cents or whole euros."""
    exact = Fraction(value)
    if round_amount:
        return f"{round(exact)} EUR"
    return f"{exact:.2f} EUR"


def format_unclassified_withholding_tax_warning(amount: Amount, round_amount: bool) -> str | None:
    if not amount:
        return None
    return (
        "Ungeklärte Kosten oder Quellensteuer (fehlende ISIN-Regel oder fehlender Bruttobetrag): "
        f"{format_amount(amount, round_amount)}"
    )


def export_details(result: Result, path: Path) -> None:
    """Export all reported tax details to a CSV file."""
    output_dataframe = pl.concat(
        [
            frame.with_columns(pl.col(columns.QUANTITY).cast(pl.Float64), pl.lit(category).alias("Kategorie"))
            if columns.QUANTITY in frame.columns
            else frame.with_columns(pl.lit(category).alias("Kategorie"))
            for frame, category in (
                (result.dividends.transactions, "Dividende"),
                (result.interest.transactions, "Zinsen"),
                (result.withholding_tax_transactions, "Quellensteuer"),
                (result.stock_sales.transactions, "Aktienverkauf"),
            )
        ],
        how="diagonal",
    )
    output_dataframe.drop(FX_RATE, strict=False).write_csv(path, separator=";")
