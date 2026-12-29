from datetime import datetime
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest

from taxes import columns
from taxes.currency_conversion import convert_to_eur
from taxes.reporting import format_amount
from taxes.tax_rules import SecurityTaxRule, SecurityTaxRules, load_security_tax_rules
from taxes.withholding_tax import (
    DOMESTIC_SHARE_FORM,
    FOREIGN_SHARE_FORM,
    FUND_FORM,
    classify_embedded_withholding_taxes,
    tag_dividend_forms,
)
from tests.fakes import FakeFXRateFetcher


def test_integration_load_security_tax_rules_reads_foreign_and_domestic_rules(tmp_path: Path) -> None:
    """TOML rules retain each security's country, treatment, and credit limit."""
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(
        """[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0

[[security]]
isin = "CH0012032048"
source_country = "CH"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
        encoding="utf-8",
    )

    rules = load_security_tax_rules(rules_file)

    assert rules.isin_rules["DE0007164600"].tax_treatment == "domestic"
    assert rules.isin_rules["CH0012032048"].source_country == "CH"
    assert rules.isin_rules["CH0012032048"].max_creditable_rate == 0.15


def test_integration_load_security_tax_rules_rejects_domestic_credit(tmp_path: Path) -> None:
    """Domestic tax rules cannot designate a foreign-tax credit."""
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(
        """[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.15
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="max_creditable_rate = 0"):
        load_security_tax_rules(rules_file)


def test_integration_load_security_tax_rules_uses_country_rule_and_allows_isin_override(tmp_path: Path) -> None:
    """Exact ISIN rules override the fallback derived from an ISIN prefix."""
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(
        """[[country]]
isin_prefix = "CH"
source_country = "CH"
tax_treatment = "foreign"
max_creditable_rate = 0.15

[[security]]
isin = "CH0012032048"
source_country = "US"
tax_treatment = "foreign"
max_creditable_rate = 0.10
""",
        encoding="utf-8",
    )

    rules = load_security_tax_rules(rules_file)

    assert rules.resolve("CH0000000000") == SecurityTaxRule("CH", "foreign", 0.15)
    assert rules.resolve("CH0012032048") == SecurityTaxRule("US", "foreign", 0.10)


def test_integration_load_security_tax_rules_rejects_invalid_country_prefix(tmp_path: Path) -> None:
    """Country defaults must use a two-letter ISIN prefix."""
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(
        """[[country]]
isin_prefix = "CHE"
source_country = "CH"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="genau zwei Buchstaben"):
        load_security_tax_rules(rules_file)


def test_default_rule_resolution() -> None:
    """DE ISINs default to domestic; every other unmapped ISIN stays unclassified."""
    # Arrange
    rules = SecurityTaxRules()

    # Act
    de_rule = rules.resolve("DE0007164600")
    us_rule = rules.resolve("US0378331005")

    # Assert
    assert de_rule is not None
    assert de_rule.source_country == "DE"
    assert de_rule.tax_treatment == "domestic"
    assert de_rule.max_creditable_rate == 0.0

    assert us_rule is None


def test_unconfigured_isin_costs_are_not_credited() -> None:
    """Without a rule, foreign costs stay unclassified instead of a 15% credit."""
    # Arrange
    dataframe = pl.DataFrame(
        {
            "ISIN": ["GB0000000001"],
            "Nettobetrag_EUR": [66.67],
            "Quellensteuer_EUR": [-10.0],
        }
    )
    rules = SecurityTaxRules()

    # Act
    classified, summary = classify_embedded_withholding_taxes(dataframe, rules)

    # Assert
    assert summary.foreign_creditable == 0.0
    assert summary.unclassified == 10.0
    assert classified["Steuerbehandlung"].to_list() == ["unclassified"]


def test_classify_embedded_withholding_taxes_applies_the_credit_limit() -> None:
    """Foreign tax is capped while domestic and unmapped non-ISIN values remain separate."""
    # Arrange
    dataframe = pl.DataFrame(
        {
            "ISIN": ["CH0012032048", "DE0007164600", "12345"],
            "Nettobetrag_EUR": [65.0, 73.625, 85.0],
            "Quellensteuer_EUR": [-35.0, -26.375, -15.0],
        }
    )
    rules = SecurityTaxRules(
        {
            "CH0012032048": SecurityTaxRule("CH", "foreign", 0.15),
            "DE0007164600": SecurityTaxRule("DE", "domestic", 0.0),
        }
    )

    # Act
    classified, summary = classify_embedded_withholding_taxes(dataframe, rules)

    # Assert
    assert summary.foreign_creditable == 15.0
    assert summary.foreign_excess == 20.0
    assert summary.domestic == 26.375
    assert summary.domestic_capital_gains_tax == 25.0
    assert summary.domestic_solidarity_surcharge == 1.375
    assert summary.unclassified == 15.0
    assert classified["Quellenstaat"].to_list() == ["CH", "DE", None]


@pytest.mark.parametrize(
    ("amount", "count", "total", "round_amount", "expected"),
    [
        ("0.60", 1, "0.50", True, "0 EUR"),
        ("0.20", 3, "0.50", True, "0 EUR"),
        ("0.09", 1, "0.075", False, "0.08 EUR"),
        ("0.01", 9, "0.075", False, "0.08 EUR"),
    ],
)
def test_foreign_withholding_tax_rounds_equally_for_single_and_split_bookings(
    amount: str, count: int, total: str, round_amount: bool, expected: str
) -> None:
    dataframe = pl.DataFrame(
        {
            columns.DATE: [datetime(2025, 1, 3)] * count,
            columns.CURRENCY: ["USD"] * count,
            columns.ISIN: ["US0378331005"] * count,
            columns.NET_AMOUNT: [Decimal("4")] * count,
            columns.WITHHOLDING_TAX: [-Decimal(amount)] * count,
        }
    )
    rules = SecurityTaxRules({"US0378331005": SecurityTaxRule("US", "foreign", 0.15)})
    converted = convert_to_eur(dataframe, FakeFXRateFetcher({"USD": 1.2}))

    _, summary = classify_embedded_withholding_taxes(converted, rules)

    assert summary.foreign_creditable == Decimal(total)
    assert summary.foreign_creditable_by_country == (("US", Decimal(total)),)
    assert format_amount(summary.foreign_creditable, round_amount) == expected


def test_foreign_withholding_tax_applies_each_cap_before_summing() -> None:
    dataframe = pl.DataFrame(
        {
            columns.DATE: [datetime(2025, 1, 3)] * 3,
            columns.CURRENCY: ["USD"] * 3,
            columns.ISIN: ["CH0012032048", "CH0038863350", "CH0038863350"],
            columns.NET_AMOUNT: [Decimal("0.20"), Decimal("0.20"), Decimal("4.00")],
            columns.WITHHOLDING_TAX: [Decimal("-0.20"), Decimal("-0.20"), Decimal("-0.02")],
        }
    )
    rules = SecurityTaxRules(
        {
            "CH0012032048": SecurityTaxRule("CH", "foreign", 0.15),
            "CH0038863350": SecurityTaxRule("CH", "foreign", 0.10),
        }
    )
    converted = convert_to_eur(dataframe, FakeFXRateFetcher({"USD": 1.2}))

    _, summary = classify_embedded_withholding_taxes(converted, rules)

    assert summary.foreign_creditable == Decimal("0.10")
    assert summary.foreign_creditable_by_country == (("CH", Decimal("0.10")),)
    assert summary.foreign_excess == Decimal("0.25")
    assert summary.swiss_refundable == Decimal("0.25")


def test_integration_load_security_tax_rules_reads_the_instrument_flag(tmp_path: Path) -> None:
    """The optional instrument flag distinguishes funds from ordinary shares."""
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(
        """[[security]]
isin = "IE00B3RBWM25"
source_country = "IE"
tax_treatment = "foreign"
max_creditable_rate = 0.0
instrument = "fund"

[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0
""",
        encoding="utf-8",
    )

    rules = load_security_tax_rules(rules_file)

    assert rules.isin_rules["IE00B3RBWM25"].instrument == "fund"
    assert rules.isin_rules["DE0007164600"].instrument == "share"


def test_integration_load_security_tax_rules_rejects_unknown_instrument(tmp_path: Path) -> None:
    """Only fund and share are valid instrument values."""
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(
        """[[security]]
isin = "IE00B3RBWM25"
source_country = "IE"
tax_treatment = "foreign"
max_creditable_rate = 0.0
instrument = "bond"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="instrument"):
        load_security_tax_rules(rules_file)


def test_tag_dividend_forms_splits_funds_domestic_and_foreign_shares() -> None:
    """Funds map to KAP-INV; shares split into German (domestic) and foreign shares."""
    # Arrange
    dataframe = pl.DataFrame({"ISIN": ["IE00B3RBWM25", "DE0007164600", "CH0038863350", "FR0000121014"]})
    rules = SecurityTaxRules(
        {
            "IE00B3RBWM25": SecurityTaxRule("IE", "foreign", 0.0, "fund"),
            "DE0007164600": SecurityTaxRule("DE", "domestic", 0.0),
            "CH0038863350": SecurityTaxRule("CH", "foreign", 0.15),
        }
    )

    # Act
    tagged = tag_dividend_forms(dataframe, rules)

    # Assert
    assert tagged["Formular"].to_list() == [
        FUND_FORM,
        DOMESTIC_SHARE_FORM,
        FOREIGN_SHARE_FORM,
        FOREIGN_SHARE_FORM,
    ]


def test_rule_lookup_finds_a_matching_isin_after_100_unmatched_isins() -> None:
    matched = "IE00B3RBWM25"
    isins = pl.Series([f"US{i:010d}" for i in range(100)] + [matched])
    rules = SecurityTaxRules({matched: SecurityTaxRule("IE", "foreign", 0.15, "fund", "mixed")})

    tagged = tag_dividend_forms(pl.DataFrame({"ISIN": isins}), rules)

    assert tagged.head(100)["Formular"].to_list() == [FOREIGN_SHARE_FORM] * 100
    assert tagged.row(-1) == (matched, FUND_FORM, "mixed")


def test_domestic_fallback_labels_dividend_but_leaves_embedded_costs_unclassified() -> None:
    frame = pl.DataFrame({"ISIN": ["DE0007164600"], "Nettobetrag_EUR": [90], "Quellensteuer_EUR": [-10]})
    rules = SecurityTaxRules()

    classified, summary = classify_embedded_withholding_taxes(frame, rules)
    tagged = tag_dividend_forms(classified, rules)

    assert tagged["Formular"].item() == DOMESTIC_SHARE_FORM
    assert tagged["Steuerbehandlung"].item() == "unclassified"
    assert summary.unclassified == 10
    assert summary.domestic == 0
