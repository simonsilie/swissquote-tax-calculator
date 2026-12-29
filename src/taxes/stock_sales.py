from collections import deque
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

import polars as pl

from taxes import columns
from taxes.currency_conversion import convert_to_eur
from taxes.fx_rates import FXRateFetcher
from taxes.money import AMOUNT_DTYPE, sum_amounts
from taxes.result import StockSalesSummary
from taxes.tax_rules import SecurityTaxRules
from taxes.transactions import PURCHASE_TYPES, SALE_TYPES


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


def convert_transactions_and_evaluate_sales(
    transactions: pl.DataFrame, tax_year: int, rules: SecurityTaxRules, fetcher: FXRateFetcher
) -> tuple[pl.DataFrame, StockSalesSummary]:
    """Match FIFO before conversion so only purchases funding this year's sales need historical rates."""
    transactions = _relevant_transactions(transactions, tax_year, rules)
    in_tax_year = pl.col(columns.DATE).dt.year() == tax_year
    transactions = transactions.with_columns(
        pl.col(column).cast(AMOUNT_DTYPE)
        for column in (columns.NET_AMOUNT, columns.WITHHOLDING_TAX)
        if column in transactions.schema and transactions.schema[column] != AMOUNT_DTYPE
    )
    try:
        matched_sales = _match_stock_sales(transactions)
    except ValueError as error:
        raise ValueError(f"Fehler: {error}") from error
    acquisition_rows = {
        allocation.purchase_row
        for sale in matched_sales
        if sale.date.year == tax_year
        for allocation in sale.allocations
    }
    required_rates = in_tax_year | pl.int_range(pl.len()).is_in(list(acquisition_rows))
    transactions = convert_to_eur(transactions, fetcher, required=required_rates)
    sales = _value_stock_sales(transactions, matched_sales, tax_year)
    gain_loss = sales[columns.GAIN_LOSS_EUR]
    return transactions.filter(in_tax_year), StockSalesSummary(
        transactions=sales,
        gains=sum_amounts(gain_loss.filter(gain_loss > 0)),
        losses=sum_amounts(gain_loss.filter(gain_loss < 0)),
    )


def _relevant_transactions(transactions: pl.DataFrame, tax_year: int, rules: SecurityTaxRules) -> pl.DataFrame:
    booking_year = pl.col(columns.DATE).dt.year()
    in_tax_year = booking_year == tax_year
    sales_in_tax_year = transactions.filter(in_tax_year & pl.col(columns.TRANSACTION_TYPE).is_in(SALE_TYPES))
    _reject_fund_sales(sales_in_tax_year, rules)

    relevant = in_tax_year
    if columns.ISIN in transactions.columns and not sales_in_tax_year.is_empty():
        isin = pl.col(columns.ISIN)
        sold_isins = sales_in_tax_year[columns.ISIN].unique()
        trades = pl.col(columns.TRANSACTION_TYPE).is_in(PURCHASE_TYPES + SALE_TYPES)
        relevant |= (booking_year < tax_year) & trades & isin.is_in(sold_isins.implode())
    return transactions.filter(relevant)


def _reject_fund_sales(sales: pl.DataFrame, rules: SecurityTaxRules) -> None:
    """Abort on sales of securities flagged ``instrument = "fund"``.

    They need fund-specific treatment (Anlage KAP-INV, Teilfreistellung);
    reporting them as ordinary Aktiengewinne would be wrong.
    """
    if columns.ISIN not in sales.columns:
        return
    fund_sale_isins = sorted(
        isin
        for isin in sales[columns.ISIN].unique().drop_nulls()
        if (rule := rules.resolve(isin)) and rule.instrument == "fund"
    )
    if fund_sale_isins:
        raise ValueError(
            'Verkäufe von Investmentfonds/ETFs (instrument = "fund") werden nicht unterstützt: '
            + ", ".join(fund_sale_isins)
            + ". Realisierte Fondsgewinne müssen separat ermittelt werden."
        )


def _match_stock_sales(dataframe: pl.DataFrame) -> list[StockSale]:
    security_transactions = dataframe.with_row_index("_fifo_row").filter(
        pl.col(columns.TRANSACTION_TYPE).is_in(PURCHASE_TYPES + SALE_TYPES)
    )
    if security_transactions.is_empty():
        return []

    required_cols = [columns.ISIN, columns.QUANTITY]
    missing = [column for column in required_cols if column not in dataframe.columns]
    if missing:
        raise ValueError(f"Fehlende Spalten für die Aktienverkäufe: {missing}")

    if (security_transactions[columns.ISIN].fill_null("") == "").any() or security_transactions[
        columns.QUANTITY
    ].is_null().any():
        raise ValueError("Aktienkäufe und -verkäufe benötigen ISIN und Anzahl")

    transactions = security_transactions.sort(columns.DATE, "_fifo_row").select(
        "_fifo_row", columns.DATE, columns.ISIN, columns.QUANTITY, columns.TRANSACTION_TYPE
    )
    lots_by_isin: dict[str, deque[tuple[int, bool, Decimal]]] = {}
    sales: list[StockSale] = []

    for row, day, isin, raw_quantity, transaction_type in transactions.iter_rows():
        quantity = _to_decimal(raw_quantity)
        if quantity <= QUANTITY_ZERO:
            raise ValueError(f"Ungültige Anzahl für {isin}: {quantity}")

        if transaction_type in PURCHASE_TYPES:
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


def _value_stock_sales(dataframe: pl.DataFrame, sales: list[StockSale], tax_year: int) -> pl.DataFrame:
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
        report_sale = sale.date.year == tax_year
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
