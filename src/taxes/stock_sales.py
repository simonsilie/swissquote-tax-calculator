from collections import deque
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

import polars as pl

from taxes import columns
from taxes.money import AMOUNT_DTYPE


# Precision for share quantities (8 decimal places = 0.00000001 shares)
QUANTITY_PRECISION = Decimal("0.00000001")
# Precision for EUR amounts (cents)
AMOUNT_PRECISION = Decimal("0.01")
QUANTITY_ZERO = Decimal("0")


@dataclass(frozen=True)
class LotAllocation:
    purchase_row: int
    quantity: Decimal
    available_quantity: Decimal


@dataclass(frozen=True)
class StockSale:
    row: int
    date: date
    isin: str
    quantity: Decimal
    allocations: list[LotAllocation]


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
    return value_stock_sales(dataframe, match_stock_sales(dataframe, purchase_types, sale_types))


def match_stock_sales(dataframe: pl.DataFrame, purchase_types: list[str], sale_types: list[str]) -> list[StockSale]:
    security_transactions = dataframe.with_row_index("_fifo_row").filter(
        pl.col(columns.TRANSACTION_TYPE).is_in(purchase_types + sale_types)
    )
    if security_transactions.is_empty():
        return []

    required_cols = [columns.ISIN, columns.QUANTITY]
    missing = [column for column in required_cols if column not in dataframe.columns]
    if missing:
        raise ValueError(f"Fehlende Spalten für die Aktienverkäufe: {missing}")

    if (security_transactions[columns.ISIN].str.strip_chars().fill_null("") == "").any() or security_transactions[
        columns.QUANTITY
    ].is_null().any():
        raise ValueError("Aktienkäufe und -verkäufe benötigen ISIN und Anzahl")

    transactions = security_transactions.sort(columns.DATE, "_fifo_row").select(
        "_fifo_row", columns.DATE, columns.ISIN, columns.QUANTITY, columns.TRANSACTION_TYPE
    )
    lots_by_isin: dict[str, deque[tuple[int, bool, Decimal]]] = {}
    sales: list[StockSale] = []

    for row, day, isin, raw_quantity, transaction_type in transactions.iter_rows():
        isin = isin.strip().upper()
        quantity = _to_decimal(raw_quantity)
        if quantity <= QUANTITY_ZERO:
            raise ValueError(f"Ungültige Anzahl für {isin}: {quantity}")

        if transaction_type in purchase_types:
            lots_by_isin.setdefault(isin, deque()).append((row, day.year < 2009, quantity))
            continue

        remaining_quantity = quantity
        allocations: list[LotAllocation] = []
        lots = lots_by_isin.get(isin, deque())
        while remaining_quantity > QUANTITY_ZERO and lots:
            purchase_row, legacy, available_quantity = lots[0]
            if legacy:
                raise ValueError(f"Aktienverkauf von {isin} betrifft einen Altbestand mit Anschaffung vor 2009.")
            matched_quantity = min(remaining_quantity, available_quantity)
            allocations.append(LotAllocation(purchase_row, matched_quantity, available_quantity))
            remaining_quantity -= matched_quantity
            if matched_quantity == available_quantity:
                lots.popleft()
            else:
                lots[0] = (purchase_row, legacy, available_quantity - matched_quantity)

        if remaining_quantity > QUANTITY_ZERO:
            raise ValueError(
                f"Für Verkauf von {isin} fehlen {remaining_quantity:.8f} Stück im FIFO-Bestand. "
                "Ergänzen Sie Käufe aus Vorjahren in der CSV."
            )

        sales.append(StockSale(row, day, isin, quantity, allocations))
    return sales


def value_stock_sales(dataframe: pl.DataFrame, sales: list[StockSale], tax_year: int | None = None) -> pl.DataFrame:
    result_schema = {
        columns.DATE: dataframe.schema.get(columns.DATE, pl.Datetime),
        columns.ISIN: pl.String,
        columns.QUANTITY: pl.Float64,
        columns.SALE_PROCEEDS_EUR: AMOUNT_DTYPE,
        columns.ACQUISITION_COST_EUR: AMOUNT_DTYPE,
        columns.GAIN_LOSS_EUR: AMOUNT_DTYPE,
    }
    if not sales:
        return pl.DataFrame(schema=result_schema)

    net_amounts = dataframe[columns.NET_AMOUNT_EUR]
    remaining_costs: dict[int, Decimal] = {}
    results: list[dict[str, object]] = []
    for sale in sales:
        report_sale = tax_year is None or sale.date.year == tax_year
        acquisition_cost_eur = Decimal("0")
        for allocation in sale.allocations:
            row = allocation.purchase_row
            if row not in remaining_costs:
                amount = net_amounts[row]
                if amount is None and not report_sale:
                    continue
                remaining_costs[row] = _to_decimal(amount, AMOUNT_PRECISION).copy_negate()
            cost = remaining_costs[row]
            # Subtract the rounded allocation to preserve the lot's total cost across years.
            matched_cost = _round_decimal(cost * allocation.quantity / allocation.available_quantity, AMOUNT_PRECISION)
            remaining_costs[row] -= matched_cost
            acquisition_cost_eur += matched_cost
        if not report_sale:
            continue

        proceeds_eur = _to_decimal(net_amounts[sale.row], AMOUNT_PRECISION)
        results.append(
            {
                columns.DATE: sale.date,
                columns.ISIN: sale.isin,
                columns.QUANTITY: float(sale.quantity),
                columns.SALE_PROCEEDS_EUR: proceeds_eur,
                columns.ACQUISITION_COST_EUR: acquisition_cost_eur,
                columns.GAIN_LOSS_EUR: _round_decimal(proceeds_eur - acquisition_cost_eur, AMOUNT_PRECISION),
            }
        )

    return pl.DataFrame(results, schema=result_schema)
