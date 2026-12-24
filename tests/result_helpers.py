"""Explicit calculation results for presentation tests, without running the pipeline."""

from datetime import datetime
from decimal import Decimal

import polars as pl

from taxes.result import DividendSummary, InterestSummary, Result, StockSalesSummary
from taxes.withholding_tax import WithholdingTaxSummary


def sample_result(*, with_tax: bool = True, swiss: bool = False) -> Result:
    gross = 65.0 if swiss else 42.5
    tax_amount = 35.0 if swiss else 7.5
    total = gross + tax_amount if with_tax else 100.0
    country = "CH" if swiss else "US"
    creditable = Decimal("15") if swiss else Decimal("7.5")
    refundable = Decimal(20) if swiss else Decimal(0)
    tax = (
        WithholdingTaxSummary(
            foreign_creditable=creditable,
            foreign_excess=refundable,
            swiss_refundable=refundable,
            foreign_creditable_by_country=((country, creditable),),
        )
        if with_tax
        else WithholdingTaxSummary()
    )
    transactions = pl.DataFrame(
        {
            "Datum": [datetime(2025, 12, 31, 15, 57, 9)],
            "Name": ["Example share"],
            "Transaktionen": ["Dividende"],
            "Nettobetrag": [gross if with_tax else total],
            "Währung": ["EUR"],
            "Nettobetrag_EUR": [gross if with_tax else total],
            "Bruttobetrag_EUR": [total],
            "Formular": ["Anlage KAP ausländisch" if with_tax else "Anlage KAP inländisch"],
            "Quellenstaat": [country if with_tax else "DE"],
            "Steuerbehandlung": ["foreign" if with_tax else "domestic"],
            "Anrechenbare_Quellensteuer_EUR": [tax.foreign_creditable],
            "Nicht_anrechenbare_Quellensteuer_EUR": [tax.foreign_excess],
            "Inlaendische_Kapitalertragsteuer_EUR": [0.0],
            "Solidaritaetszuschlag_EUR": [0.0],
            "Nicht_klassifizierte_Steuer_EUR": [0.0],
        }
    )
    if with_tax:
        transactions = transactions.with_columns(
            pl.lit(-tax_amount).alias("Kosten"), pl.lit(-tax_amount).alias("Quellensteuer_EUR")
        )
    empty = transactions.head(0)
    sales = pl.DataFrame(
        schema={
            "Datum": pl.Datetime,
            "ISIN": pl.String,
            "Anzahl": pl.Float64,
            "Verkaufserloes_EUR": pl.Float64,
            "Anschaffungskosten_EUR": pl.Float64,
            "Gewinn_Verlust_EUR": pl.Float64,
        }
    )
    return Result(
        tax_year=2025,
        df=transactions,
        tax_year_df=transactions,
        dividends=DividendSummary(
            transactions=transactions,
            domestic_shares=empty if with_tax else transactions,
            foreign_shares=transactions if with_tax else empty,
            funds=empty,
            total_domestic_shares=Decimal(0) if with_tax else Decimal(str(total)),
            total_foreign_shares=Decimal(str(total)) if with_tax else Decimal(0),
            total_funds=Decimal(0),
            tax_summary=tax,
        ),
        interest=InterestSummary(transactions=empty, total=Decimal(0), tax_summary=WithholdingTaxSummary()),
        stock_sales=StockSalesSummary(transactions=sales, total=Decimal(0), gains=Decimal(0), losses=Decimal(0)),
        withholding_tax_transactions=empty,
        standalone_tax_summary=WithholdingTaxSummary(),
        withholding_tax_summary=tax,
    )
