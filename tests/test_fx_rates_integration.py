import json
from datetime import date
from pathlib import Path

import pytest

from taxes.fx_rates import DailyFXRateFetcher, JsonFXRateCache
from tests.fakes import FakeJsonAPI


def test_daily_rates_survive_a_new_fetcher(tmp_path: Path) -> None:
    # Arrange
    cache_file = tmp_path / "cache" / "fx_rates.json"
    fetcher = DailyFXRateFetcher(
        cache_file=cache_file, fetch_json=FakeJsonAPI({"rates": {"USD": 1.09, "CHF": 0.94}}), offline=False
    )
    fetcher.get_rates_for_date(date(2024, 6, 15))

    # Act
    second = DailyFXRateFetcher(cache_file=cache_file, fetch_json=FakeJsonAPI(), offline=False)
    rates = second.get_rates_for_date(date(2024, 6, 15))

    # Assert
    assert rates == {"USD": 1.09, "CHF": 0.94, "EUR": 1.0}
    assert json.loads(cache_file.read_text(encoding="utf-8")) == {"2024-06-15": rates}
    assert not cache_file.with_suffix(".tmp").exists()


def test_fallback_is_not_written_to_disk(tmp_path: Path) -> None:
    # Arrange
    cache_file = tmp_path / "fx_rates.json"
    fetcher = DailyFXRateFetcher(cache_file=cache_file, fetch_json=FakeJsonAPI(), offline=True)

    # Act
    rate = fetcher.get_rate(date(2025, 6, 2), "USD")

    # Assert
    assert rate == 1.05
    assert not cache_file.exists()


def test_corrupt_cache_raises(tmp_path: Path) -> None:
    # Arrange
    cache_file = tmp_path / "fx_rates.json"
    cache_file.write_text("{truncated", encoding="utf-8")
    cache = JsonFXRateCache(cache_file)

    # Act / Assert
    with pytest.raises(json.JSONDecodeError):
        cache.load()


def test_missing_cache_starts_empty(tmp_path: Path) -> None:
    # Arrange
    cache = JsonFXRateCache(tmp_path / "missing.json")

    # Act
    rates = cache.load()

    # Assert
    assert rates == {}


@pytest.mark.parametrize("content", ["[]", '{"2025-01-15": []}', '{"2025-01-15": {"USD": 0}}'])
def test_invalid_cache_contents_raise(tmp_path: Path, content: str) -> None:
    # Arrange
    cache_file = tmp_path / "fx_rates.json"
    cache_file.write_text(content, encoding="utf-8")
    cache = JsonFXRateCache(cache_file)

    # Act / Assert
    with pytest.raises(ValueError, match="Invalid FX rate"):
        cache.load()


def test_cache_read_error_propagates(tmp_path: Path) -> None:
    # Arrange
    cache = JsonFXRateCache(tmp_path)

    # Act / Assert
    with pytest.raises(IsADirectoryError):
        cache.load()


def test_fetcher_reports_unreadable_cache(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Wechselkurs-Cache") as caught:
        DailyFXRateFetcher(cache_file=tmp_path, offline=True)

    assert isinstance(caught.value.__cause__, IsADirectoryError)
    assert str(tmp_path) in str(caught.value)


def test_cache_write_error_propagates(tmp_path: Path) -> None:
    # Arrange
    parent = tmp_path / "file"
    parent.write_text("not a directory", encoding="utf-8")
    cache = JsonFXRateCache(parent / "fx_rates.json")

    # Act / Assert
    with pytest.raises(FileExistsError):
        cache.save({"2025-01-15": {"USD": 1.05}})


def test_invalid_offline_setting_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange
    monkeypatch.setenv("SWISSQUOTE_TAX_OFFLINE", "tru")

    # Act / Assert
    with pytest.raises(ValueError, match="Invalid SWISSQUOTE_TAX_OFFLINE"):
        DailyFXRateFetcher(cache_file=tmp_path / "fx_rates.json", fetch_json=FakeJsonAPI())


def test_clear_cache_removes_only_the_given_file(tmp_path: Path) -> None:
    # Arrange
    cache_file = tmp_path / "fx_rates.json"
    cache_file.write_text("{}", encoding="utf-8")

    # Act
    removed = DailyFXRateFetcher.clear_cache(cache_file)
    removed_again = DailyFXRateFetcher.clear_cache(cache_file)

    # Assert
    assert removed is True
    assert removed_again is False
    assert not cache_file.exists()
