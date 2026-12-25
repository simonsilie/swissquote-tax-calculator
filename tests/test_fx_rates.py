from datetime import date
from email.message import Message
import json
from random import Random
from urllib.error import HTTPError, URLError

import pytest

from taxes.fx_rates import DailyFXRateFetcher, _fetch_with_retry
from tests.fakes import FakeJsonAPI, FakeUrlOpener, MemoryFXRateCache


def test_eur_rate_needs_no_api_request() -> None:
    # Arrange
    fetcher = DailyFXRateFetcher(cache=MemoryFXRateCache(), fetch_json=FakeJsonAPI(), offline=False)

    # Act
    rate = fetcher.get_rate(date(2024, 1, 15), "EUR")

    # Assert
    assert rate == 1.0


def test_daily_rates_are_persisted_and_reused() -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(
        cache=cache, fetch_json=FakeJsonAPI({"rates": {"USD": 1.09004, "CHF": 0.94}}), offline=False
    )

    # Act
    rates = fetcher.get_rates_for_date(date(2024, 6, 15))
    cached = DailyFXRateFetcher(cache=cache, fetch_json=FakeJsonAPI(), offline=False)
    reloaded_rates = cached.get_rates_for_date(date(2024, 6, 15))

    # Assert
    assert rates == {"USD": 1.09004, "CHF": 0.94, "EUR": 1.0}
    assert reloaded_rates == rates
    assert cache.rates == {"2024-06-15": rates}


def test_usd_rate_does_not_require_chf() -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(cache=cache, fetch_json=FakeJsonAPI({"rates": {"USD": 1.05}}), offline=False)

    # Act
    rate = fetcher.get_rate(date(2025, 1, 15), "USD")

    # Assert
    assert rate == 1.05
    assert cache.rates == {"2025-01-15": {"EUR": 1.0, "USD": 1.05}}


def test_fetching_another_currency_keeps_cached_rates_for_the_same_day() -> None:
    # Arrange
    day = date(2025, 1, 15)
    cache = MemoryFXRateCache()
    api = FakeJsonAPI(
        {"rates": {"USD": 1.05, "CHF": 0.94, "GBP": 0.83}},
        {"rates": {"USD": 1.06, "CHF": 0.94, "JPY": 160.0}},
    )
    fetcher = DailyFXRateFetcher(cache=cache, fetch_json=api, offline=False)

    # Act
    gbp = fetcher.get_rate(day, "GBP")
    usd = fetcher.get_rate(day, "USD")
    jpy = fetcher.get_rate(day, "JPY")
    cached_gbp = fetcher.get_rate(day, "GBP")
    reloaded = DailyFXRateFetcher(cache=cache, fetch_json=FakeJsonAPI(), offline=False)

    # Assert
    assert gbp == cached_gbp == reloaded.get_rate(day, "GBP") == 0.83
    assert usd == fetcher.get_rate(day, "USD") == reloaded.get_rate(day, "USD") == 1.05
    assert jpy == reloaded.get_rate(day, "JPY") == 160.0


@pytest.mark.parametrize(("year", "expected"), [(2020, 1.1421), (2024, 1.0825)])
def test_explicit_offline_rates_stay_out_of_persistent_cache(year: int, expected: float) -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(cache=cache, fetch_json=FakeJsonAPI(), offline=True)

    # Act
    rate = fetcher.get_rate(date(year, 1, 1), "USD")
    repeated_rate = fetcher.get_rate(date(year, 1, 1), "USD")

    # Assert
    assert rate == expected
    assert repeated_rate == expected
    assert cache.rates == {}


def test_failed_request_does_not_block_a_later_api_request() -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(
        cache=cache, fetch_json=FakeJsonAPI(None, {"rates": {"USD": 1.0801, "CHF": 0.94}}), offline=False
    )

    # Act
    with pytest.raises(ValueError, match="invalid response"):
        fetcher.get_rate(date(2025, 6, 2), "USD")
    rate = fetcher.get_rate(date(2025, 6, 2), "USD")

    # Assert
    assert rate == 1.0801
    assert cache.rates["2025-06-02"]["USD"] == 1.0801


@pytest.mark.parametrize(
    "response",
    [
        {"rates": {"CHF": 0.9394, "USD": 1.03}},
        {"rates": {"2025-01-15": {"CHF": 0.9394, "USD": 1.03}}},
    ],
)
def test_daily_api_response_shapes(response: dict[object, object]) -> None:
    # Arrange
    fetcher = DailyFXRateFetcher(cache=MemoryFXRateCache(), fetch_json=FakeJsonAPI(response), offline=False)

    # Act
    rates = fetcher.get_rates_for_date(date(2025, 1, 15))

    # Assert
    assert rates == {"EUR": 1.0, "USD": 1.03, "CHF": 0.9394}


@pytest.mark.parametrize(
    "response",
    [None, [], {}, {"rates": []}, {"rates": {"JPY": 150.0}}, {"rates": {"2025-01-15": []}}],
)
def test_unusable_api_responses_raise(response: object) -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(cache=cache, fetch_json=lambda url: response, offline=False)

    # Act
    with pytest.raises(ValueError, match="Frankfurter API"):
        fetcher.get_rate(date(2025, 1, 15), "USD")

    # Assert
    assert cache.rates == {}


def test_offline_mode_uses_fallback_even_with_cached_daily_rates() -> None:
    # Arrange
    fetcher = DailyFXRateFetcher(
        cache=MemoryFXRateCache({"2025-01-15": {"USD": 1.10}}), fetch_json=FakeJsonAPI(), offline=True
    )

    # Act
    rate = fetcher.get_rate(date(2025, 1, 15), "USD")

    # Assert
    assert rate == 1.05


def test_fetch_with_retry_succeeds_after_transient_failures() -> None:
    # Arrange
    opener = FakeUrlOpener(URLError("connection reset"), b"{truncated", b'{"rates": {"USD": 1.05}}')
    delays: list[float] = []
    random = Random(0)
    expected_random = Random(0)

    # Act
    data = _fetch_with_retry(
        "https://api.frankfurter.dev/v1/2025-01-15",
        open_url=opener,
        sleep=delays.append,
        jitter=random.uniform,
    )

    # Assert
    assert data == {"rates": {"USD": 1.05}}
    assert delays == [1.0 + expected_random.uniform(0, 0.5), 2.0 + expected_random.uniform(0, 1.0)]


@pytest.mark.parametrize("status", [None, 408, 429, 503])
def test_fetch_with_retry_gives_up_after_max_attempts(status: int | None) -> None:
    # Arrange
    error = (
        URLError("network down")
        if status is None
        else HTTPError("https://example.test", status, "error", Message(), None)
    )
    opener = FakeUrlOpener(error, error, error)
    delays: list[float] = []

    # Act
    with pytest.raises(RuntimeError, match="after 3 attempts") as caught:
        _fetch_with_retry(
            "https://api.frankfurter.dev/v1/2025-01-15",
            max_attempts=3,
            open_url=opener,
            sleep=delays.append,
            jitter=Random(0).uniform,
        )

    # Assert
    assert caught.value.__cause__ is error
    assert len(delays) == 2
    assert 1.0 <= delays[0] <= 1.5
    assert 2.0 <= delays[1] <= 3.0


def test_fetch_with_retry_does_not_retry_client_errors() -> None:
    # Arrange
    error = HTTPError("https://example.test", 404, "Not Found", Message(), None)
    # A second response would succeed if the client error were incorrectly retried.
    opener = FakeUrlOpener(error, b'{"rates": {"USD": 1.05}}')
    delays: list[float] = []

    # Act
    with pytest.raises(HTTPError) as caught:
        _fetch_with_retry(
            "https://api.frankfurter.dev/v1/2025-01-15",
            open_url=opener,
            sleep=delays.append,
            jitter=Random(0).uniform,
        )

    # Assert
    assert caught.value is error
    assert delays == []


@pytest.mark.parametrize("rate", [None, "1.05", True, 0, -1, float("nan"), float("inf")])
def test_invalid_daily_rate_raises_without_persisting(rate: object) -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(
        cache=cache, fetch_json=FakeJsonAPI({"rates": {"USD": rate, "CHF": 0.94}}), offline=False
    )

    # Act
    with pytest.raises(ValueError, match="Invalid FX rate"):
        fetcher.get_rate(date(2025, 1, 15), "USD")

    # Assert
    assert cache.rates == {}


def test_missing_requested_currency_raises() -> None:
    # Arrange
    cache = MemoryFXRateCache()
    fetcher = DailyFXRateFetcher(
        cache=cache, fetch_json=FakeJsonAPI({"rates": {"USD": 1.05, "CHF": 0.94}}), offline=False
    )

    # Act
    with pytest.raises(ValueError, match="no GBP rate"):
        fetcher.get_rate(date(2025, 1, 15), "GBP")

    # Assert
    assert cache.rates == {}


@pytest.mark.parametrize(("year", "currency"), [(2025, "GBP"), (2019, "USD")])
def test_missing_offline_rate_raises(year: int, currency: str) -> None:
    # Arrange
    fetcher = DailyFXRateFetcher(cache=MemoryFXRateCache(), fetch_json=FakeJsonAPI(), offline=True)

    # Act / Assert
    with pytest.raises(ValueError, match="No offline FX rate"):
        fetcher.get_rate(date(year, 1, 1), currency)


def test_exhausted_malformed_json_retries_preserve_error() -> None:
    # Arrange
    delays: list[float] = []
    opener = FakeUrlOpener(b"{truncated", b"{truncated")

    # Act
    with pytest.raises(RuntimeError, match="after 2 attempts") as caught:
        _fetch_with_retry(
            "https://example.test", max_attempts=2, open_url=opener, sleep=delays.append, jitter=Random(0).uniform
        )

    # Assert
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)
    assert len(delays) == 1


def test_zero_attempts_raises_without_requesting() -> None:
    # Arrange
    opener = FakeUrlOpener()

    # Act / Assert
    with pytest.raises(ValueError, match="max_attempts"):
        _fetch_with_retry("https://example.test", max_attempts=0, open_url=opener)


def test_cache_save_failure_cannot_be_bypassed_on_a_second_request() -> None:
    # Arrange
    error = OSError("cache unavailable")

    class UnwritableCache(MemoryFXRateCache):
        def save(self, rates: dict[str, dict[str, float]]) -> None:
            raise error

    cache = UnwritableCache()
    response: dict[object, object] = {"rates": {"USD": 1.05, "CHF": 0.94}}
    fetcher = DailyFXRateFetcher(cache=cache, fetch_json=FakeJsonAPI(response, response), offline=False)

    # Act
    with pytest.raises(OSError) as first:
        fetcher.get_rate(date(2025, 1, 15), "USD")
    with pytest.raises(OSError) as second:
        fetcher.get_rate(date(2025, 1, 15), "USD")

    # Assert
    assert first.value is error
    assert second.value is error
    assert cache.rates == {}
