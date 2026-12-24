from decimal import Decimal
from pathlib import Path

import pytest

from taxes.service import TaxConfig, calculate_taxes
from tests.fakes import FakeFXRateFetcher


CSV_CONTENT = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;US ETF;US0000000001;85.00;-15.00;USD
"""

FUND_SALE_CSV_CONTENT = """Datum;Transaktionen;Name;ISIN;Anzahl;Nettobetrag;Kosten;Währung
01-01-2025 09:00:00;Kauf;World ETF;IE00B3RBWM25;10.0;-1000.00;0.00;EUR
01-03-2025 09:00:00;Verkauf;World ETF;IE00B3RBWM25;10.0;1200.00;0.00;EUR
"""

CUSTOM_HEADER_CSV_CONTENT = """Date;Type;Name;ISIN;Amount;Kosten;Quellensteuer;Currency
31-12-2025 15:57:09;Dividende;US ETF;US0000000001;85.00;-1.00;-15.00;USD
"""

FUND_RULES_TOML = """[[security]]
isin = "IE00B3RBWM25"
source_country = "IE"
tax_treatment = "foreign"
max_creditable_rate = 0.0
instrument = "fund"
"""


def write_csv(tmp_path: Path) -> Path:
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text(CSV_CONTENT, encoding="latin1")
    return csv_file


def test_local_rules_are_loaded_with_an_injected_rate_source(tmp_path: Path) -> None:
    """calculate_taxes converts amounts with the injected rate source."""
    # Arrange
    (tmp_path / "withholding-tax-rules.toml").write_text(
        '[[country]]\nisin_prefix = "US"\nsource_country = "US"\n'
        'tax_treatment = "foreign"\nmax_creditable_rate = 0.15\n',
        encoding="utf-8",
    )
    fetcher = FakeFXRateFetcher({"USD": 2.0, "CHF": 1.0})
    config = TaxConfig(csv_file=write_csv(tmp_path), tax_year=2025, fx_fetcher=fetcher)

    # Act
    result = calculate_taxes(config)

    # Assert
    # 85.00 USD net + 15.00 USD tax = 100.00 USD gross at 2.0 USD/EUR = 50 EUR
    assert result.dividends.total_foreign_shares == pytest.approx(50.0)
    assert result.withholding_tax_summary.foreign_creditable == pytest.approx(7.5)
    assert result.withholding_tax_summary.unclassified == pytest.approx(0.0)


@pytest.mark.parametrize("transaction_type", ["Dividende", "Zinsen auf Einlagen"])
def test_unclassified_costs_do_not_increase_reported_income(tmp_path: Path, transaction_type: str) -> None:
    # Arrange
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text(
        "Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung\n"
        f"31-12-2025 15:57:09;{transaction_type};US0000000001;85.00;-15.00;USD\n",
        encoding="latin1",
    )
    fetcher = FakeFXRateFetcher({"USD": 2.0, "CHF": 1.0})
    config = TaxConfig(csv_file=csv_file, tax_year=2025, fx_fetcher=fetcher)

    # Act
    result = calculate_taxes(config)

    # Assert
    income = result.dividends if transaction_type == "Dividende" else result.interest
    assert result.foreign_capital_income == Decimal("42.50")
    assert income.transactions["Bruttobetrag_EUR"].to_list() == [Decimal("42.50")]
    assert result.withholding_tax_summary.foreign_creditable == 0
    assert result.withholding_tax_summary.unclassified == Decimal("7.50")


def test_calculate_taxes_accepts_a_currency_supported_by_the_injected_source(tmp_path: Path) -> None:
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text(
        "Datum;Transaktionen;Nettobetrag;Währung\n31-12-2025 15:57:09;Zinsen auf Einlagen;85.00;GBP\n",
        encoding="latin1",
    )
    config = TaxConfig(csv_file=csv_file, fx_fetcher=FakeFXRateFetcher({"GBP": 0.85}))

    result = calculate_taxes(config)

    assert result.interest.total == pytest.approx(100.0)


def test_fund_sales_are_not_reported_as_stock_sales(tmp_path: Path) -> None:
    """Sales of securities flagged ``instrument = "fund"`` abort instead of misreporting."""
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text(FUND_SALE_CSV_CONTENT, encoding="latin1")
    rules_file = tmp_path / "withholding-tax-rules.toml"
    rules_file.write_text(FUND_RULES_TOML, encoding="utf-8")

    with pytest.raises(ValueError, match="IE00B3RBWM25"):
        calculate_taxes(
            TaxConfig(
                csv_file=csv_file,
                tax_year=2025,
                fx_fetcher=FakeFXRateFetcher({"USD": 1.0}),
                withholding_tax_rules_path=rules_file,
            )
        )


def test_nonstandard_headers_are_rejected(tmp_path: Path) -> None:
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text(CUSTOM_HEADER_CSV_CONTENT, encoding="latin1")

    with pytest.raises(ValueError, match="Datum"):
        calculate_taxes(TaxConfig(csv_file=csv_file))
