from decimal import Decimal
from fractions import Fraction
from http.client import HTTPException

import polars as pl

from taxes import columns
from taxes.fx_rates import FXRateFetcher
from taxes.money import AMOUNT_DTYPE, sum_amounts

FX_RATE = "_fx_rate"
_BOOKING_COLUMNS = {
    columns.NET_AMOUNT_EUR: columns.NET_AMOUNT,
    columns.WITHHOLDING_TAX_EUR: columns.WITHHOLDING_TAX,
}


def convert_to_eur(dataframe: pl.DataFrame, fetcher: FXRateFetcher) -> pl.DataFrame:
    unique_pairs = dataframe.select(pl.col(columns.DATE).dt.date(), columns.CURRENCY).unique()
    rate_rows = []
    for day, currency in unique_pairs.iter_rows():
        try:
            rate = fetcher.get_rate(day, currency)
        except (OSError, RuntimeError, ValueError, HTTPException) as error:
            raise ValueError(f"Wechselkurs für {currency} am {day} konnte nicht abgerufen werden: {error}") from error
        rate_rows.append((day, currency, Decimal(str(rate))))
    rates = pl.DataFrame(
        rate_rows, schema={"_fx_date": pl.Date, columns.CURRENCY: pl.String, FX_RATE: AMOUNT_DTYPE}, orient="row"
    )
    dataframe = dataframe.with_columns(
        pl.col(columns.DATE).dt.date().alias("_fx_date"),
        *(pl.col(column).cast(AMOUNT_DTYPE) for column in _BOOKING_COLUMNS.values() if column in dataframe),
    )
    return (
        dataframe.join(rates, on=["_fx_date", columns.CURRENCY], how="left", maintain_order="left")
        .with_columns(
            (pl.col(amount_col) / pl.col(FX_RATE)).alias(eur_col)
            for eur_col, amount_col in _BOOKING_COLUMNS.items()
            if amount_col in dataframe.columns
        )
        .drop("_fx_date")
    )


def add_gross_income(dataframe: pl.DataFrame) -> pl.DataFrame:
    return dataframe.with_columns((_gross_booking_amount(dataframe) / pl.col(FX_RATE)).alias(columns.GROSS_AMOUNT_EUR))


def _gross_booking_amount(dataframe: pl.DataFrame) -> pl.Expr:
    net = pl.col(columns.NET_AMOUNT)
    if columns.WITHHOLDING_TAX not in dataframe.columns:
        return net
    recognized = pl.col(columns.TAX_TREATMENT).is_in(["domestic", "foreign"])
    return net - pl.when(recognized).then(pl.col(columns.WITHHOLDING_TAX).fill_null(0)).otherwise(0)


def sum_eur_amounts(dataframe: pl.DataFrame, eur_col: str) -> Fraction:
    if FX_RATE not in dataframe.columns:
        return Fraction(sum_amounts(dataframe[eur_col]))

    amount = (
        _gross_booking_amount(dataframe) if eur_col == columns.GROSS_AMOUNT_EUR else pl.col(_BOOKING_COLUMNS[eur_col])
    )
    by_rate = dataframe.group_by(FX_RATE).agg(amount.sum().alias(eur_col))
    return sum((Fraction(total) / Fraction(rate) for rate, total in by_rate.iter_rows()), Fraction())
