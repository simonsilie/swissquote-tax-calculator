from collections import deque
from decimal import Decimal, ROUND_HALF_UP

import polars as pl

from taxes import columns
from taxes.money import AMOUNT_DTYPE


# Precision for share quantities (8 decimal places = 0.00000001 shares)
QUANTITY_PRECISION = Decimal("0.00000001")
# Precision for EUR amounts (cents)
AMOUNT_PRECISION = Decimal("0.01")
QUANTITY_ZERO = Decimal("0")


def _to_decimal(value: Decimal | float | int | str | None, precision: Decimal = QUANTITY_PRECISION) -> Decimal:
    """Safely convert a value to Decimal, treating None as 0.

    Converts via ``str`` first so that binary floating-point artifacts
    (e.g. 0.1 as 0.1000000000000000055511151231257827) are avoided.
    """
    if value is None:
        return Decimal("0")
    return Decimal(str(value)).quantize(precision, rounding=ROUND_HALF_UP)


def _round_decimal(value: Decimal, precision: Decimal = QUANTITY_PRECISION) -> Decimal:
    """Round to the given precision."""
    return value.quantize(precision, rounding=ROUND_HALF_UP)


def calculate_realized_stock_results(
    dataframe: pl.DataFrame,
    purchase_types: list[str],
    sale_types: list[str],
) -> pl.DataFrame:
    """Calculate realized stock gains and losses using FIFO cost-basis matching.

    Uses Decimal for precise financial arithmetic to avoid floating-point errors.

    Raises:
        ValueError: If required columns are missing, data is incomplete, or
            the FIFO lot inventory is insufficient for a sale.
    """
    result_schema = {
        columns.DATE: dataframe.schema.get(columns.DATE, pl.Datetime),
        columns.ISIN: pl.String,
        columns.QUANTITY: pl.Float64,
        columns.SALE_PROCEEDS_EUR: AMOUNT_DTYPE,
        columns.ACQUISITION_COST_EUR: AMOUNT_DTYPE,
        columns.GAIN_LOSS_EUR: AMOUNT_DTYPE,
    }
    security_transactions = dataframe.filter(pl.col(columns.TRANSACTION_TYPE).is_in(purchase_types + sale_types))
    if security_transactions.is_empty():
        return pl.DataFrame(schema=result_schema)

    required_cols = [columns.ISIN, columns.QUANTITY]
    missing = [column for column in required_cols if column not in dataframe.columns]
    if missing:
        raise ValueError(f"Fehlende Spalten für die Aktienverkäufe: {missing}")

    if (security_transactions[columns.ISIN].str.strip_chars().fill_null("") == "").any() or security_transactions[
        columns.QUANTITY
    ].is_null().any():
        raise ValueError("Aktienkäufe und -verkäufe benötigen ISIN und Anzahl")

    transactions = security_transactions.sort(columns.DATE).to_dicts()
    lots_by_isin: dict[str, deque[tuple[bool, dict[str, Decimal]]]] = {}
    results: list[dict[str, object]] = []

    for transaction in transactions:
        isin = str(transaction[columns.ISIN]).strip()
        quantity = _to_decimal(transaction[columns.QUANTITY])
        transaction_type = str(transaction[columns.TRANSACTION_TYPE])
        if quantity <= QUANTITY_ZERO:
            raise ValueError(f"Ungültige Anzahl für {isin}: {quantity}")

        if transaction_type in purchase_types:
            cost_eur = _to_decimal(transaction[columns.NET_AMOUNT_EUR], AMOUNT_PRECISION).copy_negate()
            legacy = transaction[columns.DATE].year < 2009
            lots_by_isin.setdefault(isin, deque()).append((legacy, {"quantity": quantity, "cost_eur": cost_eur}))
            continue

        remaining_quantity = quantity
        acquisition_cost_eur = Decimal("0")
        lots = lots_by_isin.get(isin, deque())
        while remaining_quantity > QUANTITY_ZERO and lots:
            legacy, lot = lots[0]
            if legacy:
                raise ValueError(f"Aktienverkauf von {isin} betrifft einen Altbestand mit Anschaffung vor 2009.")
            matched_quantity = min(remaining_quantity, lot["quantity"])
            # cost_eur is total cost for the lot. Allocate rounded cents once and
            # subtract exactly that allocation so the lot's total cost is conserved
            # and a later sale cannot reuse it.
            matched_cost = _round_decimal(lot["cost_eur"] * matched_quantity / lot["quantity"], AMOUNT_PRECISION)
            acquisition_cost_eur += matched_cost
            lot["cost_eur"] = lot["cost_eur"] - matched_cost
            lot["quantity"] = _round_decimal(lot["quantity"] - matched_quantity)
            remaining_quantity = _round_decimal(remaining_quantity - matched_quantity)
            if lot["quantity"] <= QUANTITY_ZERO:
                lots.popleft()

        if remaining_quantity > QUANTITY_ZERO:
            raise ValueError(
                f"Für Verkauf von {isin} fehlen {remaining_quantity:.8f} Stück im FIFO-Bestand. "
                "Ergänzen Sie Käufe aus Vorjahren in der CSV."
            )

        proceeds_eur = _to_decimal(transaction[columns.NET_AMOUNT_EUR], AMOUNT_PRECISION)
        acquisition_cost_eur = _round_decimal(acquisition_cost_eur, AMOUNT_PRECISION)
        results.append(
            {
                columns.DATE: transaction[columns.DATE],
                columns.ISIN: isin,
                columns.QUANTITY: float(quantity),
                columns.SALE_PROCEEDS_EUR: proceeds_eur,
                columns.ACQUISITION_COST_EUR: acquisition_cost_eur,
                columns.GAIN_LOSS_EUR: _round_decimal(proceeds_eur - acquisition_cost_eur, AMOUNT_PRECISION),
            }
        )

    return pl.DataFrame(results, schema=result_schema)
