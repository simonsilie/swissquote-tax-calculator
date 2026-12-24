"""Classify withholding taxes using explicit ISIN-based tax rules."""

from dataclasses import dataclass, replace
from decimal import Decimal

import polars as pl

from taxes import columns
from taxes.money import AMOUNT_DTYPE, ZERO, sum_amounts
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

    foreign_creditable: Decimal = ZERO
    foreign_excess: Decimal = ZERO
    domestic: Decimal = ZERO
    domestic_capital_gains_tax: Decimal = ZERO
    domestic_solidarity_surcharge: Decimal = ZERO
    unclassified: Decimal = ZERO
    foreign_creditable_by_country: tuple[tuple[str, Decimal], ...] = ()
    swiss_refundable: Decimal = ZERO

    def __add__(self, other: "WithholdingTaxSummary") -> "WithholdingTaxSummary":
        """Combine summaries from distinct transaction categories."""
        return WithholdingTaxSummary(
            foreign_creditable=self.foreign_creditable + other.foreign_creditable,
            foreign_excess=self.foreign_excess + other.foreign_excess,
            domestic=self.domestic + other.domestic,
            domestic_capital_gains_tax=self.domestic_capital_gains_tax + other.domestic_capital_gains_tax,
            domestic_solidarity_surcharge=self.domestic_solidarity_surcharge + other.domestic_solidarity_surcharge,
            unclassified=self.unclassified + other.unclassified,
            foreign_creditable_by_country=tuple(
                sorted(
                    {
                        country: sum(
                            (
                                a
                                for c, a in self.foreign_creditable_by_country + other.foreign_creditable_by_country
                                if c == country
                            ),
                            ZERO,
                        )
                        for country, _ in self.foreign_creditable_by_country + other.foreign_creditable_by_country
                    }.items()
                )
            ),
            swiss_refundable=self.swiss_refundable + other.swiss_refundable,
        )

    def with_domestic_amounts(self, transactions: pl.DataFrame) -> "WithholdingTaxSummary":
        capital_gains_tax = sum_amounts(transactions[columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR])
        surcharge = sum_amounts(transactions[columns.SOLIDARITY_SURCHARGE_EUR])
        return replace(
            self,
            domestic=capital_gains_tax + surcharge,
            domestic_capital_gains_tax=capital_gains_tax,
            domestic_solidarity_surcharge=surcharge,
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
        .with_columns(amount.abs().fill_null(0).alias("_raw_tax"))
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
        gross_income = pl.col(columns.NET_AMOUNT_EUR).cast(AMOUNT_DTYPE).abs().fill_null(0) + raw_tax
        creditable_rate = pl.col("max_creditable_rate").cast(pl.String).cast(AMOUNT_DTYPE)
        classified = classified.with_columns(
            pl.when(foreign & (raw_tax > 0))
            .then(pl.min_horizontal(raw_tax, gross_income * creditable_rate))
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
        pl.when(treatment == "domestic").then(raw_tax if embedded else -amount).otherwise(0).alias("_domestic_tax"),
        pl.when(treatment.is_in(["unclassified", "foreign_without_gross_income"]))
        .then(raw_tax)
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

    foreign_rows = classified.filter(foreign)
    country_totals = (
        foreign_rows.filter(pl.col("source_country").is_not_null())
        .group_by("source_country")
        .agg(pl.col(columns.CREDITABLE_TAX_EUR).sum())
        .sort("source_country")
    )
    summary = WithholdingTaxSummary(
        foreign_creditable=sum_amounts(classified[columns.CREDITABLE_TAX_EUR]),
        foreign_excess=sum_amounts(classified[columns.EXCESS_TAX_EUR]),
        domestic=sum_amounts(classified["_domestic_tax"]),
        domestic_capital_gains_tax=sum_amounts(classified[columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR]),
        domestic_solidarity_surcharge=sum_amounts(classified[columns.SOLIDARITY_SURCHARGE_EUR]),
        unclassified=sum_amounts(classified[columns.UNCLASSIFIED_TAX_EUR]),
        foreign_creditable_by_country=tuple(country_totals.iter_rows()),
        swiss_refundable=sum_amounts(foreign_rows.filter(pl.col("source_country") == "CH")[columns.EXCESS_TAX_EUR]),
    )
    return classified.drop(*matched_rules.columns, "_raw_tax", "_domestic_tax"), summary
