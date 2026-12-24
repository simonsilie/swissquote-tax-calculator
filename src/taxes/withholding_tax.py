"""Classify withholding taxes using explicit ISIN-based tax rules."""

from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
import tomllib

import polars as pl
from loguru import logger

from taxes import columns
from taxes.money import AMOUNT_DTYPE, ZERO, sum_amounts

from typing import overload

CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER = Decimal("1.055")

FUND_FORM = "Anlage KAP-INV"
DOMESTIC_SHARE_FORM = "Anlage KAP inländisch"
FOREIGN_SHARE_FORM = "Anlage KAP ausländisch"

TEILFREISTELLUNG_RATES: dict[str, float] = {
    "equity": 0.30,
    "mixed": 0.15,
    "real_estate": 0.60,
    "foreign_real_estate": 0.80,
    "other": 0.00,
}


@dataclass(frozen=True)
class SecurityTaxRule:
    """Tax treatment for dividends from one security."""

    source_country: str
    tax_treatment: str
    max_creditable_rate: float
    instrument: str = "share"
    fund_type: str | None = None


class SecurityTaxRules(dict[str, SecurityTaxRule]):
    """Tax rules with exact ISIN rules taking precedence over ISIN prefixes."""

    def __init__(
        self,
        rules: dict[str, SecurityTaxRule] | None = None,
        country_rules: dict[str, SecurityTaxRule] | None = None,
    ) -> None:
        super().__init__(rules or {})
        self.country_rules = country_rules if country_rules is not None else {}

    @overload
    def get(self, key: str, default: None = None, /) -> SecurityTaxRule | None: ...

    @overload
    def get(self, key: str, default: SecurityTaxRule, /) -> SecurityTaxRule: ...

    @overload
    def get[T](self, key: str, default: T, /) -> SecurityTaxRule | T: ...

    def get(self, key: str, default: object = None, /) -> object:
        if not key:
            return default
        rule = self._resolve_rule(key)
        if rule is not None:
            return rule
        logger.debug(f"ISIN {key} without explicit rule — stays unclassified")
        return default

    def _resolve_rule(self, isin: str, *, allow_domestic_fallback: bool = True) -> SecurityTaxRule | None:
        if not isin:
            return None
        isin_upper = isin.upper()
        prefix = isin_upper[:2]
        rule = super().get(isin_upper, self.country_rules.get(prefix))
        if rule is not None:
            return rule
        if allow_domestic_fallback and prefix == "DE":
            return SecurityTaxRule(source_country="DE", tax_treatment="domestic", max_creditable_rate=0.0)
        return None

    def get_rules_for_isins(
        self, isins: pl.Series, isin_col_name: str = "isin", *, allow_domestic_fallback: bool = True
    ) -> pl.DataFrame:
        """
        Vectorized rule lookup for a Polars Series of ISINs.

        Returns a DataFrame with columns:
        - {isin_col_name}: the original ISIN (same name as input column)
        - source_country: resolved source country (or None)
        - tax_treatment: "domestic", "foreign", or None
        - max_creditable_rate: float (or 0.0 if None)
        - instrument: "fund" or "share" (or "share" if None)
        - fund_type: fund type string or None
        """
        # Convert to list for processing (small overhead, but avoids complex Polars UDF)
        isin_list = isins.to_list()

        results = []
        for isin in isin_list:
            rule = self._resolve_rule(str(isin) if isin else "", allow_domestic_fallback=allow_domestic_fallback)
            if rule:
                results.append(
                    {
                        isin_col_name: isin,
                        "source_country": rule.source_country,
                        "tax_treatment": rule.tax_treatment,
                        "max_creditable_rate": rule.max_creditable_rate,
                        "instrument": rule.instrument,
                        "fund_type": rule.fund_type,
                    }
                )
            else:
                results.append(
                    {
                        isin_col_name: isin,
                        "source_country": None,
                        "tax_treatment": None,
                        "max_creditable_rate": 0.0,
                        "instrument": "share",
                        "fund_type": None,
                    }
                )

        return pl.DataFrame(
            results,
            schema={
                isin_col_name: pl.String,
                "source_country": pl.String,
                "tax_treatment": pl.String,
                "max_creditable_rate": pl.Float64,
                "instrument": pl.String,
                "fund_type": pl.String,
            },
        )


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


def _load_tax_rule(entry: dict[str, object], identifier: str) -> SecurityTaxRule:
    try:
        source_country = str(entry["source_country"]).upper()
        tax_treatment = str(entry["tax_treatment"])
        raw_max_creditable_rate = entry["max_creditable_rate"]
        if isinstance(raw_max_creditable_rate, bool) or not isinstance(raw_max_creditable_rate, (int, float, str)):
            raise ValueError(
                f"max_creditable_rate für {identifier} hat ungültigen Typ: {type(raw_max_creditable_rate).__name__}"
            )
        max_creditable_rate = float(raw_max_creditable_rate)
    except (KeyError, ValueError) as error:
        raise ValueError(
            f"Jede Regel für {identifier} benötigt source_country, tax_treatment und max_creditable_rate"
        ) from error

    if tax_treatment not in {"domestic", "foreign"}:
        raise ValueError(f"Ungültige tax_treatment für {identifier}: {tax_treatment!r}")
    if not 0 <= max_creditable_rate <= 1:
        raise ValueError(f"max_creditable_rate für {identifier} muss zwischen 0 und 1 liegen")
    if tax_treatment == "domestic" and max_creditable_rate != 0:
        raise ValueError(f"Eine domestic-Regel für {identifier} muss max_creditable_rate = 0 setzen")

    if "instrument" not in entry:
        logger.debug(f"Instrument not specified for {identifier}, defaulting to 'share'")
    instrument = str(entry.get("instrument", "share")).lower()
    if instrument not in {"fund", "share"}:
        raise ValueError(f"Ungültige instrument-Angabe für {identifier}: {instrument!r} (erlaubt: fund, share)")

    fund_type: str | None = None
    if "fund_type" in entry:
        raw_fund_type = str(entry["fund_type"]).lower()
        valid_fund_types = TEILFREISTELLUNG_RATES
        if raw_fund_type not in valid_fund_types:
            raise ValueError(
                f"Ungültige fund_type-Angabe für {identifier}: {raw_fund_type!r} "
                f"(erlaubt: {', '.join(sorted(valid_fund_types))})"
            )
        if instrument != "fund":
            raise ValueError(f"fund_type für {identifier} ist nur für instrument='fund' erlaubt")
        fund_type = raw_fund_type

    return SecurityTaxRule(source_country, tax_treatment, max_creditable_rate, instrument, fund_type)


def load_security_tax_rules(path: Path | None) -> SecurityTaxRules:
    """Load tax rules keyed by exact ISIN or a two-letter ISIN prefix."""
    if path is None:
        return SecurityTaxRules()

    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError as error:
        raise ValueError(f"Regeldatei '{path}' nicht gefunden") from error
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Ungültige TOML-Regeldatei '{path}': {error}") from error

    country_rules: dict[str, SecurityTaxRule] = {}
    rules = SecurityTaxRules(country_rules=country_rules)
    country_entries = config.get("country", [])
    for entry in country_entries:
        try:
            isin_prefix = str(entry["isin_prefix"]).upper()
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Jede [[country]]-Regel benötigt isin_prefix") from error

        if len(isin_prefix) != 2 or not isin_prefix.isalpha():
            raise ValueError(f"isin_prefix muss aus genau zwei Buchstaben bestehen: {isin_prefix!r}")
        if isin_prefix in country_rules:
            raise ValueError(f"ISIN-Präfix {isin_prefix} ist mehrfach in der Regeldatei definiert")

        country_rules[isin_prefix] = _load_tax_rule(entry, f"ISIN-Präfix {isin_prefix}")

    security_entries = config.get("security", [])
    for entry in security_entries:
        try:
            isin = str(entry["isin"]).upper()
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Jede [[security]]-Regel benötigt isin") from error
        if isin in rules:
            raise ValueError(f"ISIN {isin} ist mehrfach in der Regeldatei definiert")

        rules[isin] = _load_tax_rule(entry, f"ISIN {isin}")

    if not country_entries and not security_entries:
        logger.warning(f"No withholding tax rules loaded from '{path}'")

    return rules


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

    if columns.ISIN in dataframe.columns:
        isin_series = dataframe[columns.ISIN]
    else:
        isin_series = pl.Series([None] * dataframe.height, dtype=pl.String)
    rules_df = rules.get_rules_for_isins(isin_series, columns.ISIN)
    rules_only = rules_df.drop(columns.ISIN)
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


def classify_embedded_withholding_taxes(
    dataframe: pl.DataFrame,
    rules: SecurityTaxRules,
) -> tuple[pl.DataFrame, WithholdingTaxSummary]:
    """Classify tax embedded in an income row and cap foreign credit by gross income.

    Vectorized implementation using Polars expressions for performance.
    """
    if columns.WITHHOLDING_TAX_EUR not in dataframe.columns:
        return dataframe, WithholdingTaxSummary()

    # Get rules for all ISINs in one vectorized call; a missing ISIN column
    # behaves like rows without an ISIN (everything unclassified).
    if columns.ISIN in dataframe.columns:
        isin_series = dataframe[columns.ISIN]
    else:
        isin_series = pl.Series([None] * dataframe.height, dtype=pl.String)
    # Kosten can contain fees even when the ISIN identifies a German security.
    rules_df = rules.get_rules_for_isins(isin_series, columns.ISIN, allow_domestic_fallback=False)

    # Join rules back to the dataframe. When the ISIN column exists in the
    # input, drop it from the rules to avoid a duplicate column; when it is
    # missing, keep the null-filled copy and drop it after the hstack to
    # keep the output schema identical to the input schema.
    if columns.ISIN in dataframe.columns:
        df_with_rules = dataframe.hstack(rules_df.drop(columns.ISIN))
    else:
        df_with_rules = dataframe.hstack(rules_df).drop(columns.ISIN)

    # Compute raw tax (absolute value, null -> 0)
    df_with_rules = df_with_rules.with_columns(
        pl.col(columns.WITHHOLDING_TAX_EUR).cast(AMOUNT_DTYPE).abs().fill_null(0).alias("_raw_tax"),
        pl.col(columns.NET_AMOUNT_EUR).cast(AMOUNT_DTYPE).abs().fill_null(0).alias("_gross_income"),
    )

    # Compute gross income = net income + raw tax
    df_with_rules = df_with_rules.with_columns(
        (pl.col("_gross_income") + pl.col("_raw_tax")).alias("_total_gross"),
    )

    amount_col = (
        columns.WITHHOLDING_TAX if columns.WITHHOLDING_TAX in dataframe.columns else columns.WITHHOLDING_TAX_EUR
    )
    # Step 1: Create source country and treatment classification
    df_with_rules = df_with_rules.with_columns(
        # Source country
        pl.col("source_country").alias(columns.SOURCE_COUNTRY),
        # Treatment classification
        pl.when(pl.col(amount_col).fill_null(0) == 0)
        .then(pl.lit("none"))
        .when(pl.col("tax_treatment").is_null())
        .then(pl.lit("unclassified"))
        .when(pl.col("tax_treatment") == "domestic")
        .then(pl.lit("domestic"))
        .otherwise(pl.lit("foreign"))
        .alias(columns.TAX_TREATMENT),
    )

    # Step 2a: Compute creditable foreign tax (capped by gross income * max_creditable_rate)
    df_with_rules = df_with_rules.with_columns(
        pl.when((pl.col(columns.TAX_TREATMENT) == "foreign") & (pl.col("_raw_tax") > 0))
        .then(
            pl.min_horizontal(
                pl.col("_raw_tax"),
                pl.col("_total_gross") * pl.col("max_creditable_rate").cast(pl.String).cast(AMOUNT_DTYPE),
            )
        )
        .otherwise(0)
        .alias(columns.CREDITABLE_TAX_EUR),
    )

    # Step 2b: Compute remaining tax amounts using creditable tax
    df_with_rules = df_with_rules.with_columns(
        # Excess foreign tax
        pl.when(pl.col(columns.TAX_TREATMENT) == "foreign")
        .then(pl.col("_raw_tax") - pl.col(columns.CREDITABLE_TAX_EUR))
        .otherwise(0)
        .alias(columns.EXCESS_TAX_EUR),
        # Domestic tax
        pl.when(pl.col(columns.TAX_TREATMENT) == "domestic")
        .then(pl.col("_raw_tax"))
        .otherwise(0)
        .alias("_domestic_tax"),
        # Unclassified tax
        pl.when(pl.col(columns.TAX_TREATMENT) == "unclassified")
        .then(pl.col("_raw_tax"))
        .otherwise(0)
        .alias(columns.UNCLASSIFIED_TAX_EUR),
    )

    # Step 3: Split domestic tax into capital gains tax and solidarity surcharge
    df_with_rules = df_with_rules.with_columns(
        (pl.col("_domestic_tax") / CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER).alias(
            columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR
        ),
        (pl.col("_domestic_tax") - (pl.col("_domestic_tax") / CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER)).alias(
            columns.SOLIDARITY_SURCHARGE_EUR
        ),
    )

    # Step 4: Compute Swiss refundable (excess for CH)
    df_with_rules = df_with_rules.with_columns(
        pl.when((pl.col(columns.TAX_TREATMENT) == "foreign") & (pl.col("source_country") == "CH"))
        .then(pl.col(columns.EXCESS_TAX_EUR))
        .otherwise(0)
        .alias("_swiss_refundable"),
    )

    # Aggregate summary values
    foreign_creditable = sum_amounts(df_with_rules[columns.CREDITABLE_TAX_EUR])
    foreign_excess = sum_amounts(df_with_rules[columns.EXCESS_TAX_EUR])
    domestic = sum_amounts(df_with_rules["_domestic_tax"])
    domestic_capital_gains_tax = sum_amounts(df_with_rules[columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR])
    domestic_solidarity_surcharge = sum_amounts(df_with_rules[columns.SOLIDARITY_SURCHARGE_EUR])
    unclassified = sum_amounts(df_with_rules[columns.UNCLASSIFIED_TAX_EUR])
    swiss_refundable = sum_amounts(df_with_rules["_swiss_refundable"])

    # Country breakdown for creditable foreign tax
    foreign_by_country = (
        df_with_rules.filter(pl.col(columns.TAX_TREATMENT) == "foreign")
        .group_by("source_country")
        .agg(pl.col(columns.CREDITABLE_TAX_EUR).sum())
        .sort("source_country")
    )
    foreign_creditable_by_country = tuple(
        (row["source_country"], row[columns.CREDITABLE_TAX_EUR])
        for row in foreign_by_country.iter_rows(named=True)
        if row["source_country"] is not None
    )

    # Drop temporary columns
    temp_cols = [
        "_raw_tax",
        "_gross_income",
        "_total_gross",
        "source_country",
        "tax_treatment",
        "max_creditable_rate",
        "instrument",
        "fund_type",
        "_domestic_tax",
        "_swiss_refundable",
    ]
    classified = df_with_rules.drop([c for c in temp_cols if c in df_with_rules.columns])

    return classified, WithholdingTaxSummary(
        foreign_creditable=foreign_creditable,
        foreign_excess=foreign_excess,
        domestic=domestic,
        domestic_capital_gains_tax=domestic_capital_gains_tax,
        domestic_solidarity_surcharge=domestic_solidarity_surcharge,
        unclassified=unclassified,
        foreign_creditable_by_country=foreign_creditable_by_country,
        swiss_refundable=swiss_refundable,
    )


def classify_standalone_withholding_taxes(
    dataframe: pl.DataFrame,
    rules: SecurityTaxRules,
) -> tuple[pl.DataFrame, WithholdingTaxSummary]:
    """Classify separate tax bookings without treating foreign tax as creditable.

    A credit limit needs the associated gross income. Such bookings therefore remain
    unclassified until their tax is included in the income transaction itself.

    Vectorized implementation using Polars expressions for performance.
    """
    if columns.NET_AMOUNT_EUR not in dataframe.columns:
        return dataframe, WithholdingTaxSummary()

    # Get rules for all ISINs in one vectorized call; a missing ISIN column
    # behaves like rows without an ISIN (everything unclassified).
    if columns.ISIN in dataframe.columns:
        isin_series = dataframe[columns.ISIN]
    else:
        isin_series = pl.Series([None] * dataframe.height, dtype=pl.String)
    rules_df = rules.get_rules_for_isins(isin_series, columns.ISIN)

    # Join rules back to the dataframe. When the ISIN column exists in the
    # input, drop it from the rules to avoid a duplicate column; when it is
    # missing, keep the null-filled copy and drop it after the hstack to
    # keep the output schema identical to the input schema.
    if columns.ISIN in dataframe.columns:
        df_with_rules = dataframe.hstack(rules_df.drop(columns.ISIN))
    else:
        df_with_rules = dataframe.hstack(rules_df).drop(columns.ISIN)

    # Compute raw tax (absolute value, null -> 0)
    df_with_rules = df_with_rules.with_columns(
        pl.col(columns.NET_AMOUNT_EUR).cast(AMOUNT_DTYPE).abs().fill_null(0).alias("_raw_tax"),
    )

    # Classify each row using Polars expressions
    # Step 1: Create source country and treatment classification
    df_with_rules = df_with_rules.with_columns(
        # Source country
        pl.col("source_country").alias(columns.SOURCE_COUNTRY),
        # Treatment classification
        pl.when(pl.col("_raw_tax") == 0)
        .then(pl.lit("none"))
        .when(pl.col("tax_treatment").is_null())
        .then(pl.lit("unclassified"))
        .when(pl.col("tax_treatment") == "domestic")
        .then(pl.lit("domestic"))
        .when(pl.col("tax_treatment") == "foreign")
        .then(pl.lit("foreign_without_gross_income"))
        .otherwise(pl.lit("unclassified"))
        .alias(columns.TAX_TREATMENT),
    )

    # Step 2: Compute tax amounts using the treatment classification
    df_with_rules = df_with_rules.with_columns(
        # Domestic tax
        pl.when(pl.col(columns.TAX_TREATMENT) == "domestic")
        .then(-pl.col(columns.NET_AMOUNT_EUR).cast(AMOUNT_DTYPE))
        .otherwise(0)
        .alias("_domestic_tax"),
        # Unclassified tax (foreign without gross income or no rule)
        pl.when(pl.col(columns.TAX_TREATMENT).is_in(["unclassified", "foreign_without_gross_income"]))
        .then(pl.col("_raw_tax"))
        .otherwise(0)
        .alias(columns.UNCLASSIFIED_TAX_EUR),
    )

    # Split domestic tax into capital gains tax and solidarity surcharge
    df_with_rules = df_with_rules.with_columns(
        (pl.col("_domestic_tax") / CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER).alias(
            columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR
        ),
        (pl.col("_domestic_tax") - (pl.col("_domestic_tax") / CAPITAL_GAINS_TAX_WITH_SOLIDARITY_MULTIPLIER)).alias(
            columns.SOLIDARITY_SURCHARGE_EUR
        ),
    )

    # Creditable foreign tax is always 0 for standalone bookings
    df_with_rules = df_with_rules.with_columns(
        pl.lit(ZERO, dtype=AMOUNT_DTYPE).alias(columns.CREDITABLE_TAX_EUR),
        pl.lit(ZERO, dtype=AMOUNT_DTYPE).alias(columns.EXCESS_TAX_EUR),
    )

    # Aggregate summary values
    domestic = sum_amounts(df_with_rules["_domestic_tax"])
    domestic_capital_gains_tax = sum_amounts(df_with_rules[columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR])
    domestic_solidarity_surcharge = sum_amounts(df_with_rules[columns.SOLIDARITY_SURCHARGE_EUR])
    unclassified = sum_amounts(df_with_rules[columns.UNCLASSIFIED_TAX_EUR])

    # Country breakdown for foreign standalone taxes (creditable = 0, tracked
    # for reporting which countries were seen without a gross-income match).
    foreign_countries = (
        df_with_rules.filter(pl.col(columns.TAX_TREATMENT) == "foreign_without_gross_income")
        .get_column("source_country")
        .unique()
        .drop_nulls()
        .sort()
        .to_list()
    )
    foreign_creditable_by_country = tuple((country, ZERO) for country in foreign_countries)

    # Drop temporary columns
    temp_cols = [
        "_raw_tax",
        "source_country",
        "tax_treatment",
        "max_creditable_rate",
        "instrument",
        "fund_type",
        "_domestic_tax",
    ]
    classified = df_with_rules.drop([c for c in temp_cols if c in df_with_rules.columns])

    return classified, WithholdingTaxSummary(
        domestic=domestic,
        domestic_capital_gains_tax=domestic_capital_gains_tax,
        domestic_solidarity_surcharge=domestic_solidarity_surcharge,
        unclassified=unclassified,
        foreign_creditable_by_country=foreign_creditable_by_country,
    )
