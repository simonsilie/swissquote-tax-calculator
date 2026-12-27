#!/usr/bin/env python3
import json
import math
import os
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import BinaryIO, ContextManager, Optional, Protocol, Sequence
from urllib.error import URLError
from urllib.parse import urlencode

from loguru import logger


FALLBACK_FX_RATES: dict[int, dict[str, float]] = {
    2025: {"USD": 1.05, "CHF": 0.93, "EUR": 1.00},
    2024: {"USD": 1.0825, "CHF": 0.9525, "EUR": 1.00},
    2023: {"USD": 1.0812, "CHF": 0.9718, "EUR": 1.00},
    2022: {"USD": 1.0534, "CHF": 1.0048, "EUR": 1.00},
    2021: {"USD": 1.1829, "CHF": 1.0811, "EUR": 1.00},
    2020: {"USD": 1.1421, "CHF": 1.0706, "EUR": 1.00},
}

DEFAULT_CURRENCIES: tuple[str, ...] = ("USD", "CHF", "EUR")
CACHE_DIR = Path.home() / ".cache" / "swissquote-tax"
CACHE_FILE = CACHE_DIR / "fx_rates_v2.json"


class FXRateFetcher(Protocol):
    """Rate source required by the conversion pipeline.

    Structural type so tests and callers can inject lightweight fakes
    without inheriting from DailyFXRateFetcher.
    """

    def get_rate(self, target_date: date, currency: str) -> float:
        """Return the EUR conversion rate for one unit of ``currency``."""
        ...


# Retry configuration for transient API failures.
API_MAX_ATTEMPTS = 3
API_INITIAL_BACKOFF_SECONDS = 1.0
API_BACKOFF_MULTIPLIER = 2.0
API_REQUEST_TIMEOUT_SECONDS = 10

# HTTP status codes considered transient and worth retrying.
HTTP_REQUEST_TIMEOUT = 408
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERRORS_START = 500


def _is_retryable_http_error(error: urllib.error.HTTPError) -> bool:
    """Only server-side and rate-limit responses are worth retrying."""
    return error.code >= HTTP_SERVER_ERRORS_START or error.code in (HTTP_REQUEST_TIMEOUT, HTTP_TOO_MANY_REQUESTS)


def _fetch_with_retry(
    url: str,
    max_attempts: int = API_MAX_ATTEMPTS,
    initial_backoff: float = API_INITIAL_BACKOFF_SECONDS,
    *,
    open_url: Callable[..., ContextManager[BinaryIO]] = urllib.request.urlopen,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
) -> object:
    """GET a JSON document with exponential backoff and jitter.

    Retries transient failures (connection errors, timeouts, HTTP 408/429/5xx).
    Malformed JSON is retried as well. Other client errors (e.g. 404) propagate
    immediately. Exhausted retries raise with the original failure as the cause.

    The HTTP opener, sleep, and jitter sources are injectable I/O boundaries.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    request = urllib.request.Request(url)
    request.add_header("User-Agent", "Mozilla/5.0 (compatible; TaxScript/1.0)")

    backoff = initial_backoff
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        last_error = None
        try:
            with open_url(request, timeout=API_REQUEST_TIMEOUT_SECONDS) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            if not _is_retryable_http_error(e):
                raise
            last_error = e
        except (URLError, TimeoutError, OSError) as e:
            last_error = e
        except json.JSONDecodeError as e:
            # Malformed response bodies are often transient (truncated HTML
            # error pages from proxies), so they are retried as well.
            last_error = e

        if attempt < max_attempts:
            sleep_seconds = backoff + jitter(0, backoff / 2)
            logger.warning(
                f"Frankfurter API attempt {attempt}/{max_attempts} failed ({last_error}); "
                f"retrying in {sleep_seconds:.1f}s"
            )
            sleep(sleep_seconds)
            backoff *= API_BACKOFF_MULTIPLIER

    raise RuntimeError(f"Frankfurter API failed for {url} after {max_attempts} attempts: {last_error}") from last_error


class FXRateCache(Protocol):
    """Persistent cache boundary; tests can supply an in-memory store."""

    def load(self) -> dict[str, dict[str, float]]: ...

    def save(self, rates: dict[str, dict[str, float]]) -> None: ...


class JsonFXRateCache:
    """Read and atomically replace the on-disk daily rate cache."""

    def __init__(self, cache_file: Path) -> None:
        self.cache_file = cache_file

    def load(self) -> dict[str, dict[str, float]]:
        try:
            with self.cache_file.open("r", encoding="utf-8") as file:
                rates = json.load(file)
        except FileNotFoundError:
            return {}
        if not isinstance(rates, dict):
            raise ValueError(f"Invalid FX rate cache in '{self.cache_file}': expected an object")
        for day, day_rates in rates.items():
            if not isinstance(day, str) or not isinstance(day_rates, dict):
                raise ValueError(f"Invalid FX rate cache entry in '{self.cache_file}': {day!r}")
            for currency, rate in day_rates.items():
                _validate_rate(rate, f"cache '{self.cache_file}', {day}, {currency}")
        return rates

    def save(self, rates: dict[str, dict[str, float]]) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = self.cache_file.with_suffix(".tmp")
        with tmp_file.open("w", encoding="utf-8") as file:
            json.dump(rates, file, ensure_ascii=False, indent=2)
        tmp_file.replace(self.cache_file)


def _validate_rate(rate: object, context: str) -> float:
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate <= 0:
        raise ValueError(f"Invalid FX rate for {context}: {rate!r}; expected a positive finite number")
    return float(rate)


class DailyFXRateFetcher:
    """Fetch daily EUR exchange rates with caching, propagating failures.

    Hardcoded approximate rates are used only in explicitly selected offline mode.

    Callers can inject a cache and JSON transport for isolated tests. An
    explicit ``offline`` value overrides the SWISSQUOTE_TAX_OFFLINE setting.
    """

    def __init__(
        self,
        cache_file: Optional[Path] = None,
        *,
        cache: FXRateCache | None = None,
        fetch_json: Callable[[str], object] = _fetch_with_retry,
        offline: bool | None = None,
    ) -> None:
        self.cache_file = cache_file or CACHE_FILE
        self._store = cache if cache is not None else JsonFXRateCache(self.cache_file)
        self._fetch_json = fetch_json
        try:
            self._cache = self._store.load()
        except OSError as error:
            raise ValueError(f"Wechselkurs-Cache konnte nicht gelesen werden: {error}") from error
        self._offline = False
        if offline is not None:
            self._offline = offline
        else:
            raw = os.environ.get("SWISSQUOTE_TAX_OFFLINE", "")
            if raw.lower() in ("1", "true", "yes"):
                self._offline = True
            elif raw and raw.lower() not in ("0", "false", "no"):
                raise ValueError(f"Invalid SWISSQUOTE_TAX_OFFLINE value '{raw}'; expected true or false")

    def _fetch_daily_from_api(self, target_date: date, currencies: Sequence[str]) -> dict[str, float]:
        date_str = target_date.isoformat()
        query = urlencode({"from": "EUR", "to": ",".join(currencies)}, safe=",")
        url = f"https://api.frankfurter.dev/v1/{date_str}?{query}"
        data = self._fetch_json(url)
        if not isinstance(data, dict):
            raise ValueError(f"Frankfurter API returned an invalid response for {date_str}: {data!r}")

        rates = data.get("rates")
        if not isinstance(rates, dict):
            raise ValueError(f"Frankfurter API response missing valid 'rates' for {date_str}")

        day_rates = rates.get(date_str, rates)
        if not isinstance(day_rates, dict):
            raise ValueError(f"Frankfurter API returned unexpected rate shape for {date_str}")
        result: dict[str, float] = {"EUR": 1.00}
        for curr in currencies:
            if curr == "EUR" or curr not in day_rates:
                continue
            result[curr] = _validate_rate(day_rates[curr], f"{date_str}, {curr}")
        return result

    def get_fallback_rates(self, year: int) -> dict[str, float]:
        if year not in FALLBACK_FX_RATES:
            raise ValueError(f"No offline FX rates for year {year}")
        return FALLBACK_FX_RATES[year]

    def get_rate(self, target_date: date, currency: str) -> float:
        if currency == "EUR":
            return 1.0

        if self._offline:
            rate = self.get_fallback_rates(target_date.year).get(currency)
            if rate is None:
                raise ValueError(f"No offline FX rate for '{currency}' on {target_date}")
            return rate

        date_str = target_date.isoformat()

        cached_rates = self._cache.get(date_str, {})
        if currency in cached_rates:
            return _validate_rate(cached_rates[currency], f"cache, {date_str}, {currency}")

        currencies = tuple(dict.fromkeys((*DEFAULT_CURRENCIES, currency)))
        daily_rates = self._fetch_daily_from_api(target_date, currencies)
        if currency not in daily_rates:
            raise ValueError(f"Frankfurter API returned no {currency} rate for {date_str}")
        updated_cache = {**self._cache, date_str: {**daily_rates, **cached_rates}}
        self._store.save(updated_cache)
        self._cache = updated_cache
        return daily_rates[currency]

    def get_rates_for_date(self, target_date: date) -> dict[str, float]:
        result = {}
        for curr in DEFAULT_CURRENCIES:
            result[curr] = self.get_rate(target_date, curr)
        return result

    @staticmethod
    def clear_cache(cache_file: Optional[Path] = None) -> bool:
        """Delete the FX rate cache file. Returns True if deleted, False if it did not exist."""
        path = cache_file or CACHE_FILE
        if not path.exists():
            return False
        path.unlink()
        return True
