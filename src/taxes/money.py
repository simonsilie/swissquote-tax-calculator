from decimal import Decimal
from fractions import Fraction

import polars as pl

AMOUNT_DTYPE = pl.Decimal(precision=38, scale=12)
ZERO = Decimal(0)

type Amount = Decimal | Fraction


def sum_amounts(amounts: pl.Series) -> Decimal:
    total = amounts.cast(AMOUNT_DTYPE).sum()
    assert isinstance(total, Decimal)
    return total
