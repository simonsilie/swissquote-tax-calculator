from decimal import Decimal
from fractions import Fraction

import polars as pl

from taxes import columns
from taxes.fx_rates import FXRateFetcher
from taxes.money import AMOUNT_DTYPE, sum_amounts

FX_RATE = "_fx_rate"


def convert_to_eur(dataframe: pl.DataFrame, fetcher: FXRateFetcher) -> pl.DataFrame:
    unique_pairs = dataframe.select(pl.col(columns.DATE).dt.date(), columns.CURRENCY).unique()
    rate_rows = [
        (day, currency, Decimal(str(fetcher.get_rate(day, currency)))) for day, currency in unique_pairs.iter_rows()
    ]
    rates = pl.DataFrame(
        rate_rows, schema={"_fx_date": pl.Date, columns.CURRENCY: pl.String, FX_RATE: AMOUNT_DTYPE}, orient="row"
    )
    dataframe = dataframe.with_columns(pl.col(columns.DATE).dt.date().alias("_fx_date"))
    return (
        dataframe.join(rates, on=["_fx_date", columns.CURRENCY], how="left")
        .with_columns(
            (amount / pl.col(FX_RATE)).alias(eur_col) for eur_col, amount in _booking_amounts(dataframe).items()
        )
        .drop("_fx_date")
    )


def _booking_amounts(dataframe: pl.DataFrame) -> dict[str, pl.Expr]:
    net = pl.col(columns.NET_AMOUNT)
    if columns.WITHHOLDING_TAX not in dataframe.columns:
        return {columns.NET_AMOUNT_EUR: net, columns.GROSS_AMOUNT_EUR: net}
    tax = pl.col(columns.WITHHOLDING_TAX)
    return {
        columns.NET_AMOUNT_EUR: net,
        columns.GROSS_AMOUNT_EUR: net + tax.abs().fill_null(0),
        columns.WITHHOLDING_TAX_EUR: tax,
    }


def sum_eur_amounts(dataframe: pl.DataFrame, eur_col: str) -> Fraction:
    if FX_RATE not in dataframe.columns:
        return Fraction(sum_amounts(dataframe[eur_col]))

    amount = _booking_amounts(dataframe)[eur_col]
    by_rate = dataframe.group_by(FX_RATE).agg(amount.sum().alias(eur_col))
    return sum((Fraction(total) / Fraction(rate) for rate, total in by_rate.iter_rows()), Fraction())
