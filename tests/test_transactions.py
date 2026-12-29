from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from taxes.transactions import detect_tax_year, load_csv


def test_detect_tax_year_raises_for_multiple_years_without_a_selection() -> None:
    # Arrange
    dataframe = pl.DataFrame({"Datum": [datetime(2024, 12, 31), datetime(2025, 1, 1)]})

    # Act / Assert
    with pytest.raises(ValueError, match="mehreren Jahren gefunden: 2024, 2025"):
        detect_tax_year(dataframe)


@pytest.mark.parametrize("isin", ['""', "   "])
def test_integration_csv_rejects_blank_trade_isin(tmp_path: Path, isin: str) -> None:
    path = tmp_path / "transactions.csv"
    path.write_text(
        f"Datum;Transaktionen;Währung;Nettobetrag;ISIN\n01-01-2025 09:00:00;Kauf;EUR;-100;{isin}\n",
        encoding="latin1",
    )

    with pytest.raises(ValueError, match=r"ISIN.*Zeile\(n\): \[2\]"):
        load_csv(path)


def test_integration_csv_trims_transaction_type(tmp_path: Path) -> None:
    path = tmp_path / "transactions.csv"
    path.write_text(
        "Datum;Transaktionen;Währung;Nettobetrag\n01-01-2025 09:00:00;Dividende ;EUR;100\n",
        encoding="latin1",
    )

    dataframe = load_csv(path)

    assert dataframe["Transaktionen"].item() == "Dividende"


def test_csv_rejects_extra_fields() -> None:
    content = "Datum;Transaktionen;Währung;Nettobetrag\n01-01-2025 09:00:00;Dividende;EUR;100;extra\n".encode("latin1")

    with pytest.raises(ValueError, match="CSV.*zu viele Felder") as error:
        load_csv(content)

    assert isinstance(error.value.__cause__, pl.exceptions.ComputeError)


def test_empty_csv_preserves_parse_error() -> None:
    with pytest.raises(ValueError, match="Fehler beim Einlesen der CSV") as error:
        load_csv(b"")

    assert isinstance(error.value.__cause__, pl.exceptions.NoDataError)
