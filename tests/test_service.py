from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from taxes.fx_rates import DailyFXRateFetcher
from taxes.reporting import format_amount
from taxes.service import TaxConfig, evaluate_transactions
from taxes.tax_rules import SecurityTaxRule, SecurityTaxRules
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

    # Act
    result = evaluate_transactions(transactions(), rules, FakeFXRateFetcher({"USD": 2.0}), tax_year=2025)

    # Assert
    # 85.00 USD net + 15.00 USD tax = 100.00 USD gross at 2.0 USD/EUR = 50 EUR
    assert result.tax_year == 2025
    assert result.dividends.total_foreign_shares == pytest.approx(50.0)
    assert result.interest.total == pytest.approx(2.0)
    assert result.withholding_tax_summary.foreign_creditable == pytest.approx(7.5)


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize("rebooked", [None, datetime(2026, 7, 1, 13), datetime(2026, 7, 2)])
@pytest.mark.parametrize("refunds", [(26.375,), (25.0, 1.375)])
def test_domestic_tax_reversal_matches_in_booking_currency(
    embedded: bool, rebooked: datetime | None, refunds: tuple[float, ...]
) -> None:
    rows = [(datetime(2026, 6, 30, 9), "Dividende", 83.625 if embedded else 110.0, -26.375 if embedded else 0.0)]
    if not embedded:
        rows.append((datetime(2026, 6, 30, 12), "Steuerrückbehalt", -26.375, 0.0))
    rows.extend((datetime(2026, 7, 1), "Steuerrückbehalt", refund, 0.0) for refund in refunds)
    if rebooked:
        rows.append((rebooked, "Steuerrückbehalt", -26.375, 0.0))
    data = pl.DataFrame(rows, schema=["Datum", "Transaktionen", "Nettobetrag", "Kosten"], orient="row").with_columns(
        pl.lit("DE0007164600").alias("ISIN"),
        pl.lit("CHF").alias("Währung"),
    )
    fetcher = DailyFXRateFetcher(
        cache=MemoryFXRateCache(
            {
                "2026-06-30": {"CHF": 1.10},
                "2026-07-01": {"CHF": 1.0 if rebooked and rebooked.day == 1 else 1.25},
                "2026-07-02": {"CHF": 1.0},
            }
        ),
        fetch_json=FakeJsonAPI(),
        offline=False,
    )
    rules = SecurityTaxRules({"DE0007164600": SecurityTaxRule("DE", "domestic", 0.0)})

    result = evaluate_transactions(data, rules, fetcher)

    assert result.tax_year == 2026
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
        ISIN=["ie00b3rbwm25"] * 3,
        Nettobetrag=[-100.0, 120.0, -100.0],
    )
    rules = SecurityTaxRules({"IE00B3RBWM25": SecurityTaxRule("IE", "foreign", 0.0, "fund")})

    # Act / Assert
    with pytest.raises(ValueError, match="IE00B3RBWM25"):
        evaluate_transactions(sales, rules, FakeFXRateFetcher({"USD": 1.0}), tax_year=2025)


@pytest.mark.parametrize("prior_booking", ["fund_sale", "jpy_interest"])
def test_only_relevant_prior_bookings_are_evaluated(prior_booking: str) -> None:
    data = transactions(
        Datum=[datetime(2025, 3, 1), datetime(2024, 5, 1), datetime(2024, 6, 1)],
        Transaktionen=["Dividende", "Kauf", "Verkauf" if prior_booking == "fund_sale" else "Zinsen auf Einlagen"],
        ISIN=["DE0007164600", "IE00B3RBWM25", "IE00B3RBWM25" if prior_booking == "fund_sale" else None],
        Nettobetrag=[100.0, -100.0, 120.0],
        Kosten=[0.0] * 3,
        Währung=["EUR", "EUR", "EUR" if prior_booking == "fund_sale" else "JPY"],
    )
    rules = SecurityTaxRules({"IE00B3RBWM25": SecurityTaxRule("IE", "foreign", 0.0, "fund")})
    fetcher = DailyFXRateFetcher(cache=MemoryFXRateCache(), fetch_json=FakeJsonAPI(), offline=True)

    result = evaluate_transactions(data, rules, fetcher, tax_year=2025)

    assert result.dividends.total_domestic_shares == 100
    assert result.interest.total == 0
    assert result.stock_sales.transactions.is_empty()


def test_evaluate_transactions_converts_with_the_delivered_daily_rate() -> None:
    data = transactions(Transaktionen=["Zinsen auf Einlagen"] * 3, Währung=["GBP"] * 3).head(1)
    data = data.with_columns(pl.lit(10000).alias("Nettobetrag"), pl.lit(0).alias("Kosten"))
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(cache=cache, fetch_json=FakeJsonAPI({"rates": {"GBP": 0.83609}}), offline=False)

    result = evaluate_transactions(data, SecurityTaxRules(), fetcher)

    assert format_amount(result.interest.total, round_amount=False) == "11960.43 EUR"
    assert cache.rates["2025-03-01"]["GBP"] == 0.83609


@pytest.mark.parametrize("later_sale_is_fund", [False, True])
def test_fifo_uses_prior_year_trades_and_skips_later_sales(later_sale_is_fund: bool) -> None:
    sales = transactions(
        Datum=[
            datetime(2024, 5, 1),
            datetime(2024, 6, 1),
            datetime(2024, 12, 1),
            datetime(2025, 1, 1),
            datetime(2026, 1, 1),
        ],
        Transaktionen=["Kauf", "Verkauf", "Kauf", "Verkauf", "Verkauf"],
        ISIN=["us0000000001", "US0000000001", "Us0000000001", "uS0000000001", "IE00B3RBWM25"],
        Anzahl=[1.0] * 5,
        Nettobetrag=[-80.0, 90.0, -100.0, 120.0, 110.0],
        Kosten=[0.0] * 5,
        Währung=["JPY", "JPY", "EUR", "EUR", "USD"],
    )
    rules = SecurityTaxRules()
    if later_sale_is_fund:
        rules.isin_rules["IE00B3RBWM25"] = SecurityTaxRule("IE", "foreign", 0.0, "fund")

    fetcher = DailyFXRateFetcher(cache=MemoryFXRateCache(), fetch_json=FakeJsonAPI(), offline=True)

    result = evaluate_transactions(sales, rules, fetcher, tax_year=2025)

    assert result.stock_sales.gains == pytest.approx(20.0)
    assert result.stock_sales.transactions["ISIN"].to_list() == ["US0000000001"]


def test_fifo_preserves_prior_partial_lot_cost_allocation() -> None:
    trades = transactions(
        Datum=[datetime(2024, 5, 1), datetime(2024, 6, 1), datetime(2025, 1, 1)],
        Transaktionen=["Kauf", "Verkauf", "Verkauf"],
        ISIN=["US0000000001"] * 3,
        Anzahl=[2.0, 1.0, 1.0],
        Nettobetrag=[-200.02, 12000.0, 120.0],
        Kosten=[0.0] * 3,
        Währung=["USD", "JPY", "EUR"],
    )

    result = evaluate_transactions(trades, SecurityTaxRules(), FakeFXRateFetcher({"USD": 2.0}), tax_year=2025)

    assert result.stock_sales.transactions["Anschaffungskosten_EUR"].item() == 50
    assert result.stock_sales.gains == 70


def test_cancelled_foreign_dividend_nets_income_and_tax() -> None:
    data = transactions(
        Datum=[datetime(2025, 3, 1), datetime(2025, 3, 2)],
        Transaktionen=["Dividende"] * 2,
        ISIN=["US0000000001"] * 2,
        Anzahl=[1.0] * 2,
        Nettobetrag=[85.0, -85.0],
        Kosten=[-15.0, 15.0],
        Währung=["EUR"] * 2,
    )
    rules = SecurityTaxRules(country_rules={"US": SecurityTaxRule("US", "foreign", 0.15)})

    result = evaluate_transactions(data, rules, FakeFXRateFetcher({}))

    assert result.foreign_capital_income == 0
    assert result.withholding_tax_summary.foreign_creditable == 0
    assert result.dividends.transactions["Bruttobetrag_EUR"].to_list() == [100, -100]
    assert result.dividends.transactions["Anrechenbare_Quellensteuer_EUR"].to_list() == [15, -15]


@pytest.mark.parametrize(("instrument", "fund_type", "taxable"), [("share", None, 100), ("fund", "equity", 70)])
@pytest.mark.parametrize("embedded", [True, False])
def test_foreign_security_with_domestic_tax_goes_to_kap(
    instrument: str, fund_type: str | None, taxable: int, embedded: bool
) -> None:
    isin = "US0000000001"
    data = transactions(
        Datum=[datetime(2025, 3, 1)] * 2,
        Transaktionen=["Dividende", "Steuerrückbehalt"],
        ISIN=[isin] * 2,
        Anzahl=[1.0] * 2,
        Nettobetrag=[73.625, 0.0] if embedded else [100.0, -26.375],
        Kosten=[-26.375, 0.0] if embedded else [0.0, 0.0],
        Währung=["EUR"] * 2,
    )
    rules = SecurityTaxRules({isin: SecurityTaxRule("US", "domestic", 0.0, instrument, fund_type)})

    result = evaluate_transactions(data, rules, FakeFXRateFetcher({}))

    assert result.dividends.income_with_domestic_tax == taxable
    assert result.foreign_capital_income == 0
    assert result.dividends.fund_distributions == {}
    assert result.withholding_tax_summary.domestic_capital_gains_tax == 25


@pytest.mark.parametrize("embedded", [True, False])
def test_split_refund_matches_one_of_two_open_charges(embedded: bool) -> None:
    rows = []
    for day, gross, tax in [(1, 200.0, 52.75), (2, 100.0, 26.375)]:
        payment = datetime(2025, 3, day, 9)
        if embedded:
            rows.append((payment, "Dividende", gross - tax, -tax))
        else:
            rows.extend([(payment, "Dividende", gross, 0.0), (payment, "Steuerrückbehalt", -tax, 0.0)])
    rows.extend(
        [
            (datetime(2025, 3, 3), "Steuerrückbehalt", 25.0, 0.0),
            (datetime(2025, 3, 4), "Steuerrückbehalt", 1.375, 0.0),
        ]
    )
    data = pl.DataFrame(rows, schema=["Datum", "Transaktionen", "Nettobetrag", "Kosten"], orient="row").with_columns(
        pl.lit("DE0007164600").alias("ISIN"),
        pl.lit("EUR").alias("Währung"),
    )
    rules = SecurityTaxRules({"DE0007164600": SecurityTaxRule("DE", "domestic", 0.0)})

    result = evaluate_transactions(data, rules, FakeFXRateFetcher({}))

    assert result.income_with_domestic_tax == 200
    assert result.dividends.total_domestic_shares_without_tax == 100
    assert result.withholding_tax_summary.domestic == 52.75


def test_unclassified_costs_for_distinct_isins_do_not_cancel_warning() -> None:
    data = transactions(
        Datum=[datetime(2025, 3, 1)] * 2,
        Transaktionen=["Dividende"] * 2,
        ISIN=["US0000000001", "US0000000002"],
        Anzahl=[1.0] * 2,
        Nettobetrag=[85.0, 85.0],
        Kosten=[-15.0, 15.0],
        Währung=["EUR"] * 2,
    )

    result = evaluate_transactions(data, SecurityTaxRules(), FakeFXRateFetcher({}))

    assert result.withholding_tax_summary.unclassified == 30


@pytest.mark.parametrize("error", [TimeoutError("timeout"), RuntimeError("retries exhausted")])
def test_rate_failure_keeps_currency_date_and_cause(error: Exception) -> None:
    def fail(url: str) -> object:
        raise error

    fetcher = DailyFXRateFetcher(cache=MemoryFXRateCache(), fetch_json=fail, offline=False)

    with pytest.raises(ValueError, match="Wechselkurs für USD am 2025-03-01") as caught:
        evaluate_transactions(transactions().head(1), SecurityTaxRules(), fetcher)

    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    ("tax_bookings", "unresolved"),
    [((-10,), False), ((10,), False), ((10, 10), False), ((25,), True), ((10, 15), True)],
)
def test_refunds_only_make_embedded_tax_uncertain_if_they_can_cancel_it(
    tax_bookings: tuple[int, ...], unresolved: bool
) -> None:
    size = 2 + len(tax_bookings)
    data = pl.DataFrame(
        dict(
            Datum=[datetime(2025, 6, 1), datetime(2025, 7, 1)] + [datetime(2025, 7, day) for day in range(2, size)],
            Transaktionen=["Dividende"] * 2 + ["Steuerrückbehalt"] * len(tax_bookings),
            ISIN=["DE0007164600"] * size,
            Nettobetrag=[75, 75, *tax_bookings],
            Kosten=[-25, -25] + [0] * len(tax_bookings),
            Währung=["EUR"] * size,
        )
    )
    rules = SecurityTaxRules({"DE0007164600": SecurityTaxRule("DE", "domestic", 0.0)})

    result = evaluate_transactions(data, rules, FakeFXRateFetcher({}))

    assert result.dividends.income_with_unresolved_tax == (200 if unresolved else 0)
    assert result.income_with_domestic_tax == (0 if unresolved else 200)
