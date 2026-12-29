from pathlib import Path

import polars as pl

from taxes import columns
from taxes.money import AMOUNT_DTYPE

TRANSACTION_ROW = "_transaction_row"
PURCHASE_TYPES: list[str] = ["Kauf"]
SALE_TYPES: list[str] = ["Verkauf"]

DATE_FORMAT = "%d-%m-%Y %H:%M:%S"
_ROW_NUMBER_LIMIT = 10
# CSV line numbering: line 1 is the header, data rows start at line 2.
_ROW_NUMBER_OFFSET = 2
_CSV_ROW = "_csv_row"


def _row_numbers(dataframe: pl.DataFrame, mask: pl.Series, limit: int = _ROW_NUMBER_LIMIT) -> list[int]:
    """Return the CSV line numbers (1-based, header = line 1) of rows matching ``mask``."""
    if _CSV_ROW not in dataframe.columns:
        dataframe = dataframe.with_row_index(_CSV_ROW, offset=_ROW_NUMBER_OFFSET)
    return dataframe.filter(mask).get_column(_CSV_ROW).head(limit).to_list()


def _format_numbered_rows(entries: list[tuple[int, object]], total: int) -> str:
    """Format ``[(line number, raw value)]`` samples plus a count of the rest."""
    lines = [f"  Zeile {number}: {value!r}" for number, value in entries]
    hidden = total - len(entries)
    if hidden > 0:
        lines.append(f"  ... und {hidden} weitere Zeilen")
    return "\n".join(lines)


def load_csv(source: Path | bytes, tax_year: int | None = None) -> pl.DataFrame:
    try:
        dataframe = pl.read_csv(
            source,
            encoding="latin1",
            separator=";",
            infer_schema=False,
        )
    except FileNotFoundError as error:
        raise ValueError(f"Fehler: Datei '{source}' nicht gefunden") from error
    except (ValueError, OSError, pl.exceptions.PolarsError) as error:
        if "found more fields than defined" in str(error):
            raise ValueError(
                "Fehler beim Einlesen der CSV: Eine Zeile enthält zu viele Felder für die Kopfzeile."
            ) from error
        raise ValueError(f"Fehler beim Einlesen der CSV: {error}") from error

    if columns.DATE not in dataframe.columns:
        raise ValueError(f"Fehler: Spalte '{columns.DATE}' nicht gefunden")

    required = [columns.TRANSACTION_TYPE, columns.CURRENCY, columns.NET_AMOUNT]
    missing = [column for column in required if column not in dataframe.columns]
    if missing:
        raise ValueError(f"Fehler: Fehlende Spalten in CSV: {missing}")

    dataframe = _validate_and_parse_dates(dataframe, columns.DATE)
    if tax_year is not None:
        dataframe = dataframe.with_row_index(_CSV_ROW, offset=_ROW_NUMBER_OFFSET).filter(
            pl.col(columns.DATE).dt.year() <= tax_year
        )
    dataframe = _parse_numeric_column(dataframe, columns.NET_AMOUNT, AMOUNT_DTYPE)
    dataframe = _parse_numeric_column(dataframe, columns.WITHHOLDING_TAX, AMOUNT_DTYPE)
    dataframe = _parse_numeric_column(dataframe, columns.QUANTITY, pl.Float64())
    dataframe = dataframe.with_columns(pl.col(columns.TRANSACTION_TYPE).str.strip_chars())
    validate_data(dataframe, columns.NET_AMOUNT, columns.CURRENCY, columns.TRANSACTION_TYPE)

    return dataframe.drop(_CSV_ROW) if tax_year is not None else dataframe


def _validate_and_parse_dates(dataframe: pl.DataFrame, date_col: str) -> pl.DataFrame:
    """Parse the date column, reporting invalid values with CSV line numbers."""
    raw_dates = dataframe.get_column(date_col)
    parsed_dates = raw_dates.str.to_datetime(format=DATE_FORMAT, strict=False)

    invalid_mask = parsed_dates.is_null()
    if invalid_mask.any():
        raw_values = dataframe.filter(invalid_mask).get_column(date_col).head(_ROW_NUMBER_LIMIT).to_list()
        total = int(invalid_mask.sum())
        entries = list(zip(_row_numbers(dataframe, invalid_mask, limit=_ROW_NUMBER_LIMIT), raw_values, strict=True))
        raise ValueError(
            f"Fehler: Ungültige Datumsformate in Spalte '{date_col}' "
            f"(erwartet '{DATE_FORMAT}', {total} betroffene Zeilen):\n"
            f"{_format_numbered_rows(entries, total)}"
        )

    return dataframe.with_columns(parsed_dates.alias(date_col))


def _parse_numeric_column(dataframe: pl.DataFrame, column: str, dtype: pl.DataType) -> pl.DataFrame:
    """Parse a numeric CSV column, reporting invalid values with line numbers.

    String values are normalized (thousand separators, decimal commas) before a
    non-strict cast. An empty cell becomes null (reported later as a missing
    value); a bare ``-`` is treated as 0, matching the Swissquote export
    convention. Unparseable and non-finite values abort with the affected rows.
    """
    if column not in dataframe.columns:
        return dataframe

    if dataframe.schema[column] != pl.String:
        return dataframe.with_columns(pl.col(column).cast(dtype).alias(column))

    raw = pl.col(column).str.strip_chars()
    cleaned = raw.str.replace_all(",", ".").str.replace_all("'", "")
    numeric = (
        pl.when(cleaned.is_null() | (cleaned == ""))
        .then(pl.lit(None, dtype=dtype))
        .when(cleaned == "-")
        .then(pl.lit(0, dtype=dtype))
        .otherwise(cleaned.cast(dtype, strict=False))
    )
    candidate = dataframe.with_columns(numeric.alias(column))

    parsed = candidate.get_column(column)
    invalid_mask = ~parsed.is_finite().fill_null(False) if dtype.is_float() else parsed.is_null()
    raw_values = dataframe.get_column(column)
    invalid_mask &= raw_values.is_not_null() & (raw_values.str.strip_chars() != "")
    if invalid_mask.any():
        samples = raw_values.filter(invalid_mask).head(_ROW_NUMBER_LIMIT).to_list()
        total = int(invalid_mask.sum())
        entries = list(zip(_row_numbers(dataframe, invalid_mask, limit=_ROW_NUMBER_LIMIT), samples, strict=True))
        raise ValueError(
            f"Fehler: Ungültige Zahlenformate in Spalte '{column}' "
            f"({total} betroffene Zeilen):\n{_format_numbered_rows(entries, total)}"
        )

    return candidate


def detect_tax_year(dataframe: pl.DataFrame, requested_year: int | None = None) -> int:
    """Detect the tax year, or select one explicitly for a historical CSV."""
    years = dataframe[columns.DATE].dt.year().drop_nulls().unique()
    if requested_year is not None:
        if requested_year not in years:
            raise ValueError(f"Fehler: Steuerjahr {requested_year} ist nicht in der CSV enthalten")
        return requested_year
    if len(years) == 0:
        raise ValueError("Fehler: Keine gültigen Daten in Datumsspalte")
    if len(years) > 1:
        years_str = ", ".join(map(str, sorted(years.to_list())))
        raise ValueError(
            f"Fehler: Transaktionen aus mehreren Jahren gefunden: {years_str}. "
            "Bitte --tax-year für das auszuwertende Jahr angeben."
        )
    return int(years[0])


def validate_data(dataframe: pl.DataFrame, amount_col: str, currency_col: str, type_col: str) -> None:
    """Validate required transaction values."""
    issues: list[str] = []

    for column in (amount_col, currency_col, type_col):
        if column not in dataframe.columns:
            continue
        values = dataframe.get_column(column)
        missing = values.is_null()
        if column in (currency_col, type_col):
            missing |= values.str.strip_chars() == ""
        if missing.any():
            numbers = _row_numbers(dataframe, missing)
            issues.append(f"Fehlende Werte in '{column}' (z.B. Zeile(n): {numbers})")

    if type_col in dataframe.columns:
        trades = dataframe.get_column(type_col).is_in(PURCHASE_TYPES + SALE_TYPES)
        if columns.ISIN in dataframe.columns:
            isins = dataframe.get_column(columns.ISIN).str.strip_chars()
            trades &= isins.fill_null("") == ""
        if trades.any():
            numbers = _row_numbers(dataframe, trades)
            issues.append(f"Fehlende Werte in '{columns.ISIN}' für Aktienkäufe/-verkäufe (z.B. Zeile(n): {numbers})")

    if issues:
        raise ValueError("Validierungsfehler:\n  - " + "\n  - ".join(issues))
