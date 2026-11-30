from datetime import datetime

import polars as pl
import pytest

from taxes.transactions import detect_tax_year


def test_detect_tax_year_raises_for_multiple_years_without_a_selection() -> None:
    # Arrange
    dataframe = pl.DataFrame({"Datum": [datetime(2024, 12, 31), datetime(2025, 1, 1)]})

    # Act / Assert
    with pytest.raises(ValueError, match="mehreren Jahren gefunden: 2024, 2025"):
        detect_tax_year(dataframe, "Datum")
