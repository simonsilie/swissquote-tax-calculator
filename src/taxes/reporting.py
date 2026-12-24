from fractions import Fraction
from pathlib import Path

import polars as pl
from loguru import logger

from taxes import columns
from taxes.currency_conversion import FX_RATE, sum_eur_amounts
from taxes.money import Amount
from taxes.result import Result, UnclassifiedWithholdingTaxWarning


def format_amount(value: Amount, round_amount: bool) -> str:
    """Format a Euro amount using half-even rounding to cents or whole euros."""
    exact = Fraction(value)
    if round_amount:
        return f"{round(exact)} EUR"
    return f"{exact:.2f} EUR"


def format_unclassified_withholding_tax_warning(
    warning: UnclassifiedWithholdingTaxWarning | None, round_amount: bool
) -> str | None:
    if warning is None:
        return None
    return (
        "Ungeklärte Kosten oder Quellensteuer (fehlende ISIN-Regel oder fehlender Bruttobetrag): "
        f"{format_amount(warning.amount, round_amount)}"
    )


def print_section(
    title: str, dataframe: pl.DataFrame, columns: tuple[str, ...], amount_col: str, round_amount: bool
) -> None:
    """Print transaction details and their total in a titled section."""
    logger.info(f"\n--- {title} ---")
    if dataframe.is_empty():
        logger.info("Keine Einträge")
        return
    display_columns = [column for column in columns if column in dataframe.columns]
    with pl.Config(
        tbl_rows=-1,
        tbl_cols=-1,
        fmt_str_lengths=100,
        tbl_hide_column_data_types=True,
        tbl_hide_dtype_separator=True,
        tbl_hide_dataframe_shape=True,
    ):
        logger.info("\n{}", dataframe.select(display_columns))
    total = sum_eur_amounts(dataframe, amount_col)
    logger.info(f"Summe: {format_amount(total, round_amount)}")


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
