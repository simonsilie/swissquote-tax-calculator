from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from taxes.fx_rates import DailyFXRateFetcher
from taxes.service import TaxConfig, evaluate_transactions
from taxes.withholding_tax import SecurityTaxRule, SecurityTaxRules
from tests.fakes import FakeFXRateFetcher, FakeJsonAPI, MemoryFXRateCache


def test_rate_source_is_optional_until_calculation() -> None:
    # Arrange
    csv_file = Path("transactions.csv")
    fetcher = FakeFXRateFetcher({"USD": 2.0})

    # Act
    default_config = TaxConfig(csv_file=csv_file)
    injected_config = TaxConfig(csv_file=csv_file, fx_fetcher=fetcher)

    # Assert
    assert default_config.fx_fetcher is None
    assert injected_config.fx_fetcher is fetcher


def transactions(**overrides: list[object]) -> pl.DataFrame:
    rows: dict[str, list[object]] = {
        "Datum": [datetime(2025, 3, 1), datetime(2025, 6, 1), datetime(2024, 6, 1)],
        "Transaktionen": ["Dividende", "Zinsen auf Einlagen", "Dividende"],
        "ISIN": ["US0000000001", None, "US0000000001"],
        "Anzahl": [1.0, 1.0, 1.0],
        "Nettobetrag": [85.0, 4.0, 85.0],
        "Kosten": [-15.0, 0.0, -15.0],
        "Währung": ["USD", "USD", "USD"],
    }
    rows.update(overrides)
    return pl.DataFrame(rows)


def test_evaluate_transactions_reports_the_selected_tax_year_in_eur() -> None:
    # Arrange
    rules = SecurityTaxRules(country_rules={"US": SecurityTaxRule("US", "foreign", 0.15)})
    config = TaxConfig(csv_file=Path("transactions.csv"), tax_year=2025)

    # Act
    result = evaluate_transactions(transactions(), rules, FakeFXRateFetcher({"USD": 2.0}), config)

    # Assert
    # 85.00 USD net + 15.00 USD tax = 100.00 USD gross at 2.0 USD/EUR = 50 EUR
    assert result.tax_year == 2025
    assert result.dividends.total_foreign_shares == pytest.approx(50.0)
    assert result.interest.total == pytest.approx(2.0)
    assert result.withholding_tax_summary.foreign_creditable == pytest.approx(7.5)


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize("rebooked", [False, True])
def test_domestic_tax_reversal_matches_in_booking_currency(embedded: bool, rebooked: bool) -> None:
    rows = [(datetime(2026, 6, 30, 9), "Dividende", 83.625 if embedded else 110.0, -26.375 if embedded else 0.0)]
    if not embedded:
        rows.append((datetime(2026, 6, 30, 12), "Steuerrückbehalt", -26.375, 0.0))
    rows.append((datetime(2026, 7, 1), "Steuerrückbehalt", 26.375, 0.0))
    if rebooked:
        rows.append((datetime(2026, 7, 2), "Steuerrückbehalt", -26.375, 0.0))
    data = pl.DataFrame(rows, schema=["Datum", "Transaktionen", "Nettobetrag", "Kosten"], orient="row").with_columns(
        pl.lit("DE0007164600").alias("ISIN"),
        pl.lit("CHF").alias("Währung"),
    )
    fetcher = DailyFXRateFetcher(
        cache=MemoryFXRateCache({"2026-06-30": {"CHF": 1.10}, "2026-07-01": {"CHF": 1.25}, "2026-07-02": {"CHF": 1.0}}),
        fetch_json=FakeJsonAPI(),
        offline=False,
    )
    rules = SecurityTaxRules({"DE0007164600": SecurityTaxRule("DE", "domestic", 0.0)})
    config = TaxConfig(csv_file=Path("transactions.csv"), tax_year=2026)

    result = evaluate_transactions(data, rules, fetcher, config)

    assert result.dividends.tax_summary.domestic == 0.0
    assert result.standalone_tax_summary.domestic == pytest.approx(26.375 if rebooked else 0.0)
    assert result.withholding_tax_summary.domestic_capital_gains_tax == pytest.approx(25.0 if rebooked else 0.0)
    assert result.withholding_tax_summary.domestic_solidarity_surcharge == pytest.approx(1.375 if rebooked else 0.0)
    assert result.dividends.total_domestic_shares_with_tax == pytest.approx(100.0 if rebooked else 0.0)
    assert result.dividends.total_domestic_shares_without_tax == pytest.approx(0.0 if rebooked else 100.0)
    assert result.dividends.total_domestic_shares_unresolved == 0.0


def test_evaluate_transactions_rejects_sales_of_funds() -> None:
    # Arrange
    sales = transactions(
        Transaktionen=["Kauf", "Verkauf", "Kauf"],
        ISIN=["IE00B3RBWM25"] * 3,
        Nettobetrag=[-100.0, 120.0, -100.0],
    )
    rules = SecurityTaxRules({"IE00B3RBWM25": SecurityTaxRule("IE", "foreign", 0.0, "fund")})
    config = TaxConfig(csv_file=Path("transactions.csv"), tax_year=2025)

    # Act / Assert
    with pytest.raises(ValueError, match="IE00B3RBWM25"):
        evaluate_transactions(sales, rules, FakeFXRateFetcher({"USD": 1.0}), config)


@pytest.mark.parametrize("later_sale_is_fund", [False, True])
def test_fifo_uses_prior_year_purchases_and_skips_later_sales(later_sale_is_fund: bool) -> None:
    sales = transactions(
        Datum=[datetime(2024, 12, 1), datetime(2025, 1, 1), datetime(2026, 1, 1)],
        Transaktionen=["Kauf", "Verkauf", "Verkauf"],
        ISIN=["US0000000001", "US0000000001", "IE00B3RBWM25"],
        Nettobetrag=[-100.0, 120.0, 110.0],
        Kosten=[0.0, 0.0, 0.0],
        Währung=["EUR", "EUR", "USD"],
    )
    rules = SecurityTaxRules()
    if later_sale_is_fund:
        rules["IE00B3RBWM25"] = SecurityTaxRule("IE", "foreign", 0.0, "fund")
    config = TaxConfig(csv_file=Path("transactions.csv"), tax_year=2025)

    result = evaluate_transactions(sales, rules, FakeFXRateFetcher({}), config)

    assert result.stock_sales.gains == pytest.approx(20.0)
    assert result.stock_sales.transactions["ISIN"].to_list() == ["US0000000001"]
    assert result.df["Datum"].dt.year().to_list() == [2024, 2025]
