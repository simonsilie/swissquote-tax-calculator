"""Classify withholding taxes using explicit ISIN-based tax rules."""

from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction

import polars as pl

from taxes import columns
from taxes.currency_conversion import FX_RATE
from taxes.money import AMOUNT_DTYPE, ZERO, Amount
from taxes.tax_rules import (
    TEILFREISTELLUNG_RATES as TEILFREISTELLUNG_RATES,
    SecurityTaxRule as SecurityTaxRule,
    SecurityTaxRules,
    load_security_tax_rules as load_security_tax_rules,
)

CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER = Decimal("1.055")

FUND_FORM = "Anlage KAP-INV"
DOMESTIC_SHARE_FORM = "Anlage KAP inländisch"
FOREIGN_SHARE_FORM = "Anlage KAP ausländisch"


@dataclass(frozen=True)
class WithholdingTaxSummary:
    """Amounts split by their German tax treatment."""

    foreign_creditable: Amount = ZERO
    foreign_excess: Amount = ZERO
    domestic: Amount = ZERO
    domestic_capital_gains_tax: Amount = ZERO
    domestic_solidarity_surcharge: Amount = ZERO
    unclassified: Amount = ZERO
    foreign_creditable_by_country: tuple[tuple[str, Amount], ...] = ()
    swiss_refundable: Amount = ZERO

    def __add__(self, other: "WithholdingTaxSummary") -> "WithholdingTaxSummary":
        """Combine summaries from distinct transaction categories."""
        country_totals: dict[str, Fraction] = defaultdict(Fraction)
        for country, amount in self.foreign_creditable_by_country + other.foreign_creditable_by_country:
            country_totals[country] += Fraction(amount)
        return WithholdingTaxSummary(
            foreign_creditable=Fraction(self.foreign_creditable) + Fraction(other.foreign_creditable),
            foreign_excess=Fraction(self.foreign_excess) + Fraction(other.foreign_excess),
            domestic=Fraction(self.domestic) + Fraction(other.domestic),
            domestic_capital_gains_tax=Fraction(self.domestic_capital_gains_tax)
            + Fraction(other.domestic_capital_gains_tax),
            domestic_solidarity_surcharge=Fraction(self.domestic_solidarity_surcharge)
            + Fraction(other.domestic_solidarity_surcharge),
            unclassified=Fraction(self.unclassified) + Fraction(other.unclassified),
            foreign_creditable_by_country=tuple(sorted(country_totals.items())),
            swiss_refundable=Fraction(self.swiss_refundable) + Fraction(other.swiss_refundable),
        )

    def with_domestic_amounts(self, transactions: pl.DataFrame, *, embedded: bool) -> "WithholdingTaxSummary":
        amount, rate, _ = _booking_amounts(transactions, embedded=embedded)
        rows = transactions.filter(pl.col(columns.TAX_TREATMENT) == "domestic").select(amount, rate)
        domestic = sum(
            (-Fraction(tax) / Fraction(fx_rate) for tax, fx_rate in rows.iter_rows()),
            Fraction(),
        )
        capital_gains_tax = domestic / Fraction(CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER)
        return replace(
            self,
            domestic=domestic,
            domestic_capital_gains_tax=capital_gains_tax,
            domestic_solidarity_surcharge=domestic - capital_gains_tax,
        )


def tag_dividend_forms(
    dataframe: pl.DataFrame,
    rules: SecurityTaxRules,
) -> pl.DataFrame:
    """Label each dividend row with its German form.

    Securities flagged ``instrument = "fund"`` map to Anlage KAP-INV. Remaining
    holdings are ordinary shares in Anlage KAP, split by source country: German
    shares are domestic capital income, every other share is foreign. The source
    country comes from a matching rule, otherwise from the two-letter ISIN prefix.
    Fund rows also receive a ``Fundart`` label for Teilfreistellung grouping.
    """
    if dataframe.is_empty():
        return dataframe.with_columns(
            pl.Series(columns.FORM, [], dtype=pl.String),
            pl.Series(columns.FUND_TYPE, [], dtype=pl.String),
        )

    rules_only = _rules_for_transactions(dataframe, rules)
    instrument = pl.col("instrument").fill_null("share")
    return dataframe.with_columns(rules_only).with_columns(
        pl.when(instrument == "fund")
        .then(pl.lit(FUND_FORM))
        .otherwise(
            pl.when(pl.col("source_country").fill_null("").str.to_uppercase() == "DE")
            .then(pl.lit(DOMESTIC_SHARE_FORM))
            .otherwise(pl.lit(FOREIGN_SHARE_FORM))
        )
        .alias(columns.FORM),
        pl.when(instrument == "fund")
        .then(pl.col("fund_type"))
        .otherwise(pl.lit(None, dtype=pl.String))
        .alias(columns.FUND_TYPE),
    )


def _rules_for_transactions(
    dataframe: pl.DataFrame, rules: SecurityTaxRules, *, allow_domestic_fallback: bool = True
) -> pl.DataFrame:
    isins = (
        dataframe[columns.ISIN] if columns.ISIN in dataframe else pl.Series([None] * dataframe.height, dtype=pl.String)
    )
    return rules.get_rules_for_isins(isins, columns.ISIN, allow_domestic_fallback=allow_domestic_fallback).drop(
        columns.ISIN
    )


def classify_embedded_withholding_taxes(
    dataframe: pl.DataFrame, rules: SecurityTaxRules
) -> tuple[pl.DataFrame, WithholdingTaxSummary]:
    """Classify tax embedded in an income row and cap foreign credit by gross income."""
    return _classify_withholding_taxes(dataframe, rules, embedded=True)


def has_embedded_domestic_tax(dataframe: pl.DataFrame) -> pl.Expr:
    if columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR not in dataframe:
        return pl.lit(False)
    tax = pl.col(columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR)
    return (tax > 0) | ((tax < 0) & (pl.col(columns.NET_AMOUNT) < 0))


def classify_standalone_withholding_taxes(
    dataframe: pl.DataFrame, rules: SecurityTaxRules
) -> tuple[pl.DataFrame, WithholdingTaxSummary]:
    """Classify separate tax bookings, which lack the gross income needed for foreign credit."""
    return _classify_withholding_taxes(dataframe, rules, embedded=False)


def _classify_withholding_taxes(
    dataframe: pl.DataFrame, rules: SecurityTaxRules, *, embedded: bool
) -> tuple[pl.DataFrame, WithholdingTaxSummary]:
    amount_col = columns.WITHHOLDING_TAX_EUR if embedded else columns.NET_AMOUNT_EUR
    if amount_col not in dataframe.columns:
        return dataframe, WithholdingTaxSummary()

    # Kosten can contain fees even when the ISIN identifies a German security.
    matched_rules = _rules_for_transactions(dataframe, rules, allow_domestic_fallback=not embedded)
    amount = pl.col(amount_col).cast(AMOUNT_DTYPE)
    raw_tax = pl.col("_raw_tax")
    presence = raw_tax
    if embedded:
        presence_col = columns.WITHHOLDING_TAX if columns.WITHHOLDING_TAX in dataframe else amount_col
        presence = pl.col(presence_col).fill_null(0)
    rule_treatment = pl.col("tax_treatment")
    foreign_rule = rule_treatment.is_not_null() if embedded else rule_treatment == "foreign"
    foreign_treatment = "foreign" if embedded else "foreign_without_gross_income"
    classified = (
        dataframe.hstack(matched_rules)
        .with_columns((-amount).fill_null(0).alias("_raw_tax"))
        .with_columns(
            pl.col("source_country").alias(columns.SOURCE_COUNTRY),
            pl.when(presence == 0)
            .then(pl.lit("none"))
            .when(rule_treatment == "domestic")
            .then(pl.lit("domestic"))
            .when(foreign_rule)
            .then(pl.lit(foreign_treatment))
            .otherwise(pl.lit("unclassified"))
            .alias(columns.TAX_TREATMENT),
        )
    )

    treatment = pl.col(columns.TAX_TREATMENT)
    foreign = treatment == foreign_treatment
    if embedded:
        gross_income = pl.col(columns.NET_AMOUNT_EUR).cast(AMOUNT_DTYPE).fill_null(0) + raw_tax
        creditable = pl.min_horizontal(
            raw_tax.abs(), gross_income.abs() * pl.col("max_creditable_rate").cast(pl.String).cast(AMOUNT_DTYPE)
        )
        classified = classified.with_columns(
            pl.when(foreign)
            .then(pl.when(raw_tax < 0).then(-creditable).otherwise(creditable))
            .otherwise(0)
            .alias(columns.CREDITABLE_TAX_EUR),
        ).with_columns(
            pl.when(foreign)
            .then(raw_tax - pl.col(columns.CREDITABLE_TAX_EUR))
            .otherwise(0)
            .alias(columns.EXCESS_TAX_EUR),
        )

    domestic_tax = pl.col("_domestic_tax")
    capital_gains_tax = domestic_tax / CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER
    classified = classified.with_columns(
        pl.when(treatment == "domestic").then(raw_tax).otherwise(0).alias("_domestic_tax"),
        pl.when(treatment.is_in(["unclassified", "foreign_without_gross_income"]))
        .then(raw_tax.abs())
        .otherwise(0)
        .alias(columns.UNCLASSIFIED_TAX_EUR),
    ).with_columns(
        capital_gains_tax.alias(columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR),
        (domestic_tax - capital_gains_tax).alias(columns.SOLIDARITY_SURCHARGE_EUR),
    )

    if not embedded:
        classified = classified.with_columns(
            pl.lit(ZERO, dtype=AMOUNT_DTYPE).alias(columns.CREDITABLE_TAX_EUR),
            pl.lit(ZERO, dtype=AMOUNT_DTYPE).alias(columns.EXCESS_TAX_EUR),
        )

    summary = _summarize_non_domestic_tax(classified, embedded=embedded).with_domestic_amounts(
        classified, embedded=embedded
    )
    return classified.drop(*matched_rules.columns, "_raw_tax", "_domestic_tax"), summary


def _booking_amounts(dataframe: pl.DataFrame, *, embedded: bool) -> tuple[pl.Expr, pl.Expr, pl.Expr]:
    tax_col = columns.WITHHOLDING_TAX if embedded else columns.NET_AMOUNT
    tax_eur_col = columns.WITHHOLDING_TAX_EUR if embedded else columns.NET_AMOUNT_EUR
    if FX_RATE in dataframe and tax_col in dataframe and columns.NET_AMOUNT in dataframe:
        return (
            pl.col(tax_col).cast(AMOUNT_DTYPE).fill_null(0),
            pl.col(FX_RATE),
            pl.col(columns.NET_AMOUNT).cast(AMOUNT_DTYPE).fill_null(0),
        )
    net_eur = pl.col(columns.NET_AMOUNT_EUR).cast(AMOUNT_DTYPE).fill_null(0)
    return pl.col(tax_eur_col).cast(AMOUNT_DTYPE).fill_null(0), pl.lit(1).alias(FX_RATE), net_eur


def _summarize_non_domestic_tax(dataframe: pl.DataFrame, *, embedded: bool) -> WithholdingTaxSummary:
    amount, fx_rate, net_amount = _booking_amounts(dataframe, embedded=embedded)
    rows = dataframe.filter(
        pl.col(columns.TAX_TREATMENT).is_in(["foreign", "unclassified", "foreign_without_gross_income"])
    )
    rows = rows.select(
        columns.TAX_TREATMENT, "source_country", "max_creditable_rate", amount.alias("_tax"), fx_rate, net_amount
    )
    creditable_total = excess_total = unclassified = swiss_refundable = Fraction()
    country_totals: dict[str, Fraction] = defaultdict(Fraction)
    for treatment, country, max_rate, tax, rate, net in rows.iter_rows():
        exchange_rate = Fraction(rate)
        withheld = -Fraction(tax) if embedded else abs(Fraction(tax))
        withheld_eur = withheld / exchange_rate
        if treatment != "foreign":
            unclassified += abs(withheld_eur)
            continue
        # The same exchange rate applies to the withheld tax and its gross-income cap.
        creditable = min(abs(withheld), abs(Fraction(net) + withheld) * Fraction(str(max_rate))) / exchange_rate
        if withheld < 0:
            creditable = -creditable
        excess = withheld_eur - creditable
        creditable_total += creditable
        excess_total += excess
        if country is not None:
            country_totals[country] += creditable
        if country == "CH":
            swiss_refundable += excess

    return WithholdingTaxSummary(
        foreign_creditable=creditable_total,
        foreign_excess=excess_total,
        unclassified=unclassified,
        foreign_creditable_by_country=tuple(sorted(country_totals.items())),
        swiss_refundable=swiss_refundable,
    )
