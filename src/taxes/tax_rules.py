"""Load and resolve tax rules for securities."""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import overload

import polars as pl
from loguru import logger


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
