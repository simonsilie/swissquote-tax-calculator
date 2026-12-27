from pathlib import Path

import polars as pl
import pytest

from tests.cli_test_helpers import run_cli


OFFLINE = {"SWISSQUOTE_TAX_OFFLINE": "true"}


@pytest.mark.parametrize(("arguments", "expected_amount"), [([], "12.34 EUR"), (["--round"], "12 EUR")])
def test_output_directory_contains_report_and_details(
    tmp_path: Path, arguments: list[str], expected_amount: str
) -> None:
    csv_content = """Datum;Transaktionen;Nettobetrag;Währung
01-01-2025 08:44:32;Zinsen auf Einlagen;12.34;EUR
"""
    output = tmp_path / "report"

    result = run_cli(csv_content, ["--output", str(output), *arguments])

    assert result.returncode == 0, result.stderr
    assert f"| Anlage KAP | 19 | Ausländische Kapitalerträge | {expected_amount} |" in (
        output / "tax_summary_elster.md"
    ).read_text(encoding="utf-8")
    assert f"Summe: {expected_amount}" in result.stdout
    assert (output / "tax_summary_elster.pdf").is_file()
    assert "Zinsen auf Einlagen" in (output / "details.csv").read_text(encoding="utf-8")


def test_csv_format_overrides_are_rejected() -> None:
    result = run_cli("", ["--sep", ","])

    assert result.returncode == 2


def test_basic_functionality_dividends_and_interest() -> None:
    """Reports dividend and interest totals using daily exchange rates."""
    csv_content = """Datum;Auftrag #;Transaktionen;Symbol;Name;ISIN;Anzahl;Stückpreis;Kosten;Aufgelaufene Zinsen;Nettobetrag;Saldo;Währung
31-12-2025 15:57:09;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;43.67;0.00;0.00;43.67;43.97;USD
01-10-2025 16:58:38;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;33.82;0.00;0.00;33.82;748.30;USD
02-07-2025 17:50:13;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;69.47;0.00;0.00;69.47;714.48;USD
01-01-2025 12:15:04;00000000;Zinsen auf Einlagen;;;;1.0;0.88;0.00;0.00;0.88;1720.09;CHF
01-01-2025 08:44:32;00000000;Zinsen auf Einlagen;;;;1.0;0.73;0.00;0.00;0.73;607.85;USD
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "STEUERJAHR 2025" in result.stdout
    assert "139.96 EUR" in result.stdout
    assert "1.64 EUR" in result.stdout


def test_basic_functionality_daily_mode() -> None:
    """Daily mode uses fallback rates when offline."""
    csv_content = """Datum;Auftrag #;Transaktionen;Symbol;Name;ISIN;Anzahl;Stückpreis;Kosten;Aufgelaufene Zinsen;Nettobetrag;Saldo;Währung
15-06-2024 15:57:09;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;100.00;0.00;0.00;100.00;100.00;USD
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "STEUERJAHR 2024" in result.stdout
    assert "92.38 EUR" in result.stdout
    assert "Keine Eintragung für Aktienverkäufe" in result.stdout


def test_multiple_years_require_an_explicit_tax_year() -> None:
    """A historical CSV needs --tax-year to identify the requested report."""
    csv_content = """Datum;Auftrag #;Transaktionen;Symbol;Name;ISIN;Anzahl;Stückpreis;Kosten;Aufgelaufene Zinsen;Nettobetrag;Saldo;Währung
31-12-2025 15:57:09;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;43.67;0.00;0.00;43.67;43.97;USD
31-12-2024 15:57:09;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;43.67;0.00;0.00;43.67;43.97;USD
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "Fehler: Transaktionen aus mehreren Jahren gefunden" in result.stderr


def test_missing_required_column_is_reported() -> None:
    """The CLI reports a missing required CSV column."""
    csv_content = """Datum;Auftrag #;Transaktionen;Symbol;Name;ISIN;Anzahl;Stückpreis;Kosten;Aufgelaufene Zinsen;Nettobetrag;Saldo
31-12-2025 15:57:09;00000000;Dividende;ETF001;"ETF_NAME_1";IE0000000001;1.0;43.67;0.00;0.00;43.67;43.97
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "Fehler: Fehlende Spalten in CSV" in result.stderr
    assert "Währung" in result.stderr


def test_withholding_tax_is_converted_and_reported() -> None:
    """A configured foreign ISIN credits Kosten up to its treaty rate."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;US ETF;US0000000001;85.00;-15.00;USD
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
        withholding_tax_rules="""[[security]]
isin = "US0000000001"
source_country = "US"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "3. Anlage KAP (Zeile 41 - Anrechenbare ausländische Steuern): 14.29 EUR" in result.stdout
    assert "Davon Quellensteuer auf Dividenden: 14.29 EUR" in result.stdout


def test_dividend_income_is_reported_gross_of_withholding_tax() -> None:
    """Declared dividend income adds back withheld tax to report the gross amount."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;US ETF;US0000000001;85.00;-15.00;USD
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
        withholding_tax_rules="""[[security]]
isin = "US0000000001"
source_country = "US"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "Anlage KAP (Ausländische Dividenden): 95.24 EUR" in result.stdout


@pytest.mark.parametrize(("year", "untaxed_line", "tax_line"), [(2025, 18, 37), (2026, 15, 39)])
def test_domestic_dividends_are_split_by_german_tax(
    tmp_path: Path, year: int, untaxed_line: int, tax_line: int
) -> None:
    csv_content = f"""Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-{year} 15:57:09;Dividende;SAP;DE0007164600;73.625;-26.375;EUR
30-12-{year} 15:57:09;Dividende;Siemens;DE0007236101;20.00;-10.00;EUR
"""

    result = run_cli(
        csv_content,
        ["--output", str(tmp_path), "--no-details"],
        withholding_tax_rules="""[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0
""",
    )

    assert result.returncode == 0, result.stderr
    assert "Zeile 7 - Kapitalerträge mit inländischem Steuerabzug): 100.00 EUR" in result.stdout
    assert f"Zeile {tax_line} - Kapitalertragsteuer: 25.00 EUR" in result.stdout
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert "| Anlage KAP | 7 | Kapitalerträge mit inländischem Steuerabzug | 100.00 EUR |" in report
    assert (
        f"| Anlage KAP | {untaxed_line} | Inländische Kapitalerträge ohne inländischen Steuerabzug | 20.00 EUR |"
        in report
    )
    assert f"| Anlage KAP | {tax_line} | Kapitalertragsteuer | 25.00 EUR |" in report


def test_separate_domestic_withholding_tax_matches_the_dividend(tmp_path: Path) -> None:
    csv_content = """Datum;Transaktionen;ISIN;Nettobetrag;Währung
30-06-2026 08:44:32;Dividende;DE0007164600;100.00;EUR
30-06-2026 12:44:32;Steuerrückbehalt;DE0007164600;-26.375;EUR
30-06-2026 12:45:00;Withholding Tax;DE0007236101;-13.1875;EUR
01-07-2026 08:44:32;Dividende;DE0007236101;50.00;EUR
15-07-2026 08:44:32;Dividende;DE0007164600;30.00;EUR
30-06-2026 08:44:32;Dividende;DE0008404005;20.00;EUR
"""

    result = run_cli(csv_content, ["--output", str(tmp_path), "--no-details"])

    assert result.returncode == 0, result.stderr
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert "| Anlage KAP | 7 | Kapitalerträge mit inländischem Steuerabzug | 150.00 EUR |" in report
    assert "| Anlage KAP | 15 | Inländische Kapitalerträge ohne inländischen Steuerabzug | 50.00 EUR |" in report
    assert "| Anlage KAP | 39 | Kapitalertragsteuer | 37.50 EUR |" in report


@pytest.mark.parametrize("rebooked", [False, True])
@pytest.mark.parametrize("embedded", [False, True])
def test_separate_domestic_tax_reversal_reduces_net_withholding(tmp_path: Path, rebooked: bool, embedded: bool) -> None:
    csv_content = "Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung\n"
    if embedded:
        csv_content += "30-06-2026 08:44:32;Dividende;DE0007164600;73.625;-26.375;EUR\n"
    else:
        csv_content += (
            "30-06-2026 08:44:32;Dividende;DE0007164600;100.00;0;EUR\n"
            "30-06-2026 12:44:32;Steuerrückbehalt;DE0007164600;-26.375;0;EUR\n"
        )
    csv_content += "01-07-2026 12:44:32;Steuerrückbehalt;DE0007164600;26.375;0;EUR\n"
    if rebooked:
        csv_content += "01-07-2026 13:44:32;Steuerrückbehalt;DE0007164600;-26.375;0;EUR\n"

    result = run_cli(
        csv_content,
        ["--output", str(tmp_path), "--no-details"],
        withholding_tax_rules="""[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0
""",
    )

    assert result.returncode == 0, result.stderr
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert f"| Anlage KAP | 39 | Kapitalertragsteuer | {25.0 if rebooked else 0.0:.2f} EUR |" in report
    assert f"| Anlage KAP | 40 | Solidaritätszuschlag | {1.375 if rebooked else 0.0:.2f} EUR |" in report
    assert ("| Anlage KAP | 7 | Kapitalerträge mit inländischem Steuerabzug | 100.00 EUR |" in report) == rebooked
    untaxed = 0.0 if rebooked else 100.0
    assert (
        f"| Anlage KAP | 15 | Inländische Kapitalerträge ohne inländischen Steuerabzug | {untaxed:.2f} EUR |" in report
    )


def test_ambiguous_domestic_withholding_is_reported_as_unresolved(tmp_path: Path) -> None:
    csv_content = """Datum;Transaktionen;ISIN;Nettobetrag;Währung
30-06-2026 08:44:32;Dividende;DE0007164600;100.00;EUR
30-06-2026 10:44:32;Dividende;DE0007164600;30.00;EUR
30-06-2026 12:44:32;Steuerrückbehalt;DE0007164600;-26.375;EUR
15-07-2026 08:44:32;Dividende;DE0007164600;20.00;EUR
"""

    result = run_cli(csv_content, ["--output", str(tmp_path), "--no-details"])

    assert result.returncode == 0, result.stderr
    assert "Dividenden mit ungeklärter Steuerzuordnung: 130.00 EUR" in result.stdout
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert "| Anlage KAP | — | Dividenden mit ungeklärter Steuerzuordnung | 130.00 EUR |" in report
    assert "| Anlage KAP | 7 |" not in report
    assert "| Anlage KAP | 15 | Inländische Kapitalerträge ohne inländischen Steuerabzug | 20.00 EUR |" in report
    assert "| Anlage KAP | 39 | Kapitalertragsteuer | 25.00 EUR |" in report


@pytest.mark.parametrize(
    ("tax_bookings", "unresolved"),
    [((-10,), False), ((10,), False), ((10, 10), False), ((25,), True), ((10, 15), True)],
)
def test_standalone_refunds_only_make_embedded_withholding_uncertain_if_they_can_cancel_it(
    tmp_path: Path, tax_bookings: tuple[int, ...], unresolved: bool
) -> None:
    csv_content = """Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung
01-06-2025 08:00:00;Dividende;DE0007164600;75.00;-25.00;EUR
01-07-2025 08:00:00;Dividende;DE0007164600;75.00;-25.00;EUR
"""
    for day, amount in enumerate(tax_bookings, start=2):
        csv_content += f"{day:02}-07-2025 08:00:00;Steuerrückbehalt;DE0007164600;{amount};0;EUR\n"

    result = run_cli(
        csv_content,
        ["--output", str(tmp_path), "--no-details"],
        withholding_tax_rules="""[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0
""",
    )

    assert result.returncode == 0, result.stderr
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert ("| Anlage KAP | — | Dividenden mit ungeklärter Steuerzuordnung | 200.00 EUR |" in report) == (unresolved)
    assert ("| Anlage KAP | 7 | Kapitalerträge mit inländischem Steuerabzug | 200.00 EUR |" in report) == (
        not unresolved
    )


def test_fund_without_type_is_reported_as_unresolved(tmp_path: Path) -> None:
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;World ETF;IE00B3RBWM25;100.00;0.00;EUR
31-12-2025 15:57:09;Dividende;Other Fund;IE0000000001;25.00;0.00;EUR
"""

    result = run_cli(
        csv_content,
        ["--output", str(tmp_path), "--no-details"],
        withholding_tax_rules="""[[security]]
isin = "IE00B3RBWM25"
source_country = "IE"
tax_treatment = "foreign"
max_creditable_rate = 0.0
instrument = "fund"

[[security]]
isin = "IE0000000001"
source_country = "IE"
tax_treatment = "foreign"
max_creditable_rate = 0.0
instrument = "fund"
fund_type = "other"
""",
    )

    assert result.returncode == 0, result.stderr
    assert "Anlage KAP-INV (Investmentfonds-/ETF-Ausschüttungen): 125.00 EUR" in result.stdout
    assert "Anlage KAP (Ausländische Dividenden): 0.00 EUR" in result.stdout
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert "| Anlage KAP-INV | — | Fondsart ungeklärt | 100.00 EUR | — | — |" in report
    assert "| Anlage KAP-INV | 8 | Sonstige Investmentfonds | 25.00 EUR | 0% | 25.00 EUR |" in report


def test_summary_combines_foreign_dividends_and_interest_in_line_19() -> None:
    """Foreign dividends and interest are shown separately and included in Zeile 19."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;Nestle;CH0038863350;40.00;0.00;EUR
30-06-2025 15:57:09;Zinsen auf Einlagen;;;10.00;0.00;EUR
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
        withholding_tax_rules="""[[security]]
isin = "CH0038863350"
source_country = "CH"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "Ausländische Dividenden): 40.00 EUR" in result.stdout
    assert "Ausländische Zinsen):   10.00 EUR" in result.stdout
    assert "Zeile 19 - Ausländische Kapitalerträge): 50.00 EUR" in result.stdout


def test_domestic_tax_position_is_reported_even_when_empty() -> None:
    """The report retains its numbering when no domestic tax was withheld."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;US ETF;US0000000001;85.00;-15.00;USD
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
        withholding_tax_rules="""[[security]]
isin = "US0000000001"
source_country = "US"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "Zeile 37 - Kapitalertragsteuer: 0.00 EUR" in result.stdout
    assert "Zeile 38 - Solidaritätszuschlag: 0.00 EUR" in result.stdout


def test_domestic_capital_gains_tax_including_soli_is_reported() -> None:
    """A domestic SAP rule reports German capital gains tax separately from foreign tax."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;SAP;DE0007164600;73.625;-26.375;EUR
"""

    result = run_cli(
        csv_content,
        ["--no-details"],
        environment=OFFLINE,
        withholding_tax_rules="""[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0
""",
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "Zeile 37 - Kapitalertragsteuer: 25.00 EUR" in result.stdout
    assert "Zeile 38 - Solidaritätszuschlag: 1.38 EUR" in result.stdout
    assert "Anrechenbare ausländische Steuern): 0.00 EUR" in result.stdout


def test_separate_withholding_tax_transaction_is_reported(tmp_path: Path) -> None:
    """Separate tax bookings need their associated gross income before crediting."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Nettobetrag;Währung
31-12-2025 15:57:09;Dividende;US ETF;US0000000001;85.00;USD
31-12-2025 15:57:09;Withholding Tax;US ETF;US0000000001;-15.00;USD
"""

    result = run_cli(
        csv_content,
        ["--no-details", "--output", str(tmp_path)],
        environment=OFFLINE,
        withholding_tax_rules="""[[security]]
isin = "US0000000001"
source_country = "US"
tax_treatment = "foreign"
max_creditable_rate = 0.15
""",
    )

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "3. Anlage KAP (Zeile 41 - Anrechenbare ausländische Steuern): 0.00 EUR" in result.stdout
    warning = "Ungeklärte Kosten oder Quellensteuer (fehlende ISIN-Regel oder fehlender Bruttobetrag): 14.29 EUR"
    assert warning in result.stdout
    markdown = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    pdf_content = (tmp_path / "tax_summary_elster.pdf").read_bytes()
    assert f"> **Warnung:** {warning}" in markdown
    assert f"<strong>Warnung:</strong> {warning}".encode() in pdf_content


def test_details_csv_includes_embedded_and_separate_withholding_tax(tmp_path: Path) -> None:
    csv_content = """Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung
31-12-2025 15:57:09;Dividende;US0000000001;90.00;-10.00;EUR
31-12-2025 15:58:09;Withholding Tax;US0000000001;-12.00;;EUR
"""

    result = run_cli(csv_content, ["--output", str(tmp_path), "--no-details"])

    assert result.returncode == 0, result.stderr
    report = (tmp_path / "tax_summary_elster.md").read_text(encoding="utf-8")
    assert "Ungeklärte Kosten oder Quellensteuer (fehlende ISIN-Regel oder fehlender Bruttobetrag): 22.00 EUR" in report
    details = pl.read_csv(tmp_path / "details.csv", separator=";")
    assert details.select("Kategorie", "Nettobetrag", "Kosten", "Nicht_klassifizierte_Steuer_EUR").rows() == [
        ("Dividende", 90.0, -10.0, 10.0),
        ("Quellensteuer", -12.0, None, 12.0),
    ]


def test_invalid_date_format_is_reported_with_row_numbers() -> None:
    """Unparseable dates abort with the expected format and affected CSV line numbers."""
    csv_content = """Datum;Transaktionen;Nettobetrag;Währung
31-12-2025 15:57:09;Dividende;10.00;EUR
not-a-date;Dividende;10.00;EUR
31-12-2025;Dividende;10.00;EUR
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "Ungültige Datumsformate in Spalte 'Datum'" in result.stderr
    assert "2 betroffene Zeilen" in result.stderr
    assert "Zeile 3: 'not-a-date'" in result.stderr
    assert "Zeile 4: '31-12-2025'" in result.stderr


def test_invalid_number_format_is_reported_with_row_numbers() -> None:
    """Unparseable amounts abort with the affected CSV line numbers."""
    csv_content = """Datum;Transaktionen;Nettobetrag;Währung
31-12-2025 15:57:09;Dividende;10.00;EUR
01-01-2025 09:00:00;Dividende;12,3a4;EUR
02-01-2025 09:00:00;Dividende;abc;EUR
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "Ungültige Zahlenformate in Spalte 'Nettobetrag'" in result.stderr
    assert "2 betroffene Zeilen" in result.stderr
    assert "Zeile 3: '12,3a4'" in result.stderr
    assert "Zeile 4: 'abc'" in result.stderr


@pytest.mark.parametrize(
    ("column", "amounts"),
    [("Nettobetrag", "{value};0;1"), ("Kosten", "10;{value};1"), ("Anzahl", "10;0;{value}")],
)
def test_non_finite_numbers_are_reported_with_row_numbers(column: str, amounts: str) -> None:
    values = ["NaN", "+inf", "-Infinity", "1e999"]
    invalid_rows = "".join(f"02-01-2025 09:00:00;Dividende;{amounts.format(value=value)};EUR\n" for value in values)
    csv_content = (
        "Datum;Transaktionen;Nettobetrag;Kosten;Anzahl;Währung\n"
        "01-01-2025 09:00:00;Dividende;10;0;1;EUR\n" + invalid_rows
    )

    result = run_cli(csv_content, ["--round"], environment=OFFLINE)

    assert result.returncode != 0
    assert f"Ungültige Zahlenformate in Spalte '{column}'" in result.stderr
    assert "4 betroffene Zeilen" in result.stderr
    for line, value in enumerate(values, start=3):
        assert f"Zeile {line}: {value!r}" in result.stderr


def test_invalid_date_diagnostics_cover_six_rows() -> None:
    """More than five invalid dates still pair every line number with its value."""
    invalid_rows = "\n".join(f"not-a-date-{n};Dividende;10.00;EUR" for n in range(1, 7))
    csv_content = f"""Datum;Transaktionen;Nettobetrag;Währung
{invalid_rows}
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "6 betroffene Zeilen" in result.stderr
    for csv_line, sample in zip(range(2, 8), range(1, 7), strict=True):
        assert f"Zeile {csv_line}: 'not-a-date-{sample}'" in result.stderr


def test_invalid_number_diagnostics_cover_six_rows() -> None:
    """More than five unparseable amounts still pair every line number with its value."""
    invalid_rows = "\n".join(f"31-12-2025 15:57:09;Dividende;junk-{n};EUR" for n in range(1, 7))
    csv_content = f"""Datum;Transaktionen;Nettobetrag;Währung
{invalid_rows}
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "6 betroffene Zeilen" in result.stderr
    for csv_line, sample in zip(range(2, 8), range(1, 7), strict=True):
        assert f"Zeile {csv_line}: 'junk-{sample}'" in result.stderr


def test_missing_values_are_reported_with_row_numbers() -> None:
    """Missing mandatory values reference the affected CSV line numbers."""
    csv_content = """Datum;Transaktionen;Nettobetrag;Währung
31-12-2025 15:57:09;Dividende;10.00;EUR
01-01-2025 09:00:00;Dividende;;EUR
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode != 0
    assert "Fehlende Werte in 'Nettobetrag'" in result.stderr
    assert "Zeile(n): [3]" in result.stderr


def test_missing_exchange_rate_is_reported_by_the_offline_source() -> None:
    csv_content = """Datum;Transaktionen;Nettobetrag;Währung
31-12-2025 15:57:09;Zinsen auf Einlagen;85.00;GBP
"""

    result = run_cli(csv_content, [])

    assert result.returncode != 0
    assert "Wechselkurs für GBP am 2025-12-31" in result.stderr
    assert "No offline FX rate for 'GBP' on 2025-12-31" in result.stderr


def test_negative_amounts_and_swissquote_conventions_parse() -> None:
    """Negative amounts, decimal commas, and '-' placeholders parse correctly."""
    csv_content = """Datum;Transaktionen;Name;ISIN;Anzahl;Nettobetrag;Kosten;Währung
01-01-2025 09:00:00;Kauf;ABC;"DE0000000001";2.0;-200,00;-;EUR
01-03-2025 09:00:00;Verkauf;ABC;"DE0000000001";2.0;250,00;0.00;EUR
"""

    result = run_cli(csv_content, ["--no-details"], environment=OFFLINE)

    assert result.returncode == 0, f"Script failed with stderr: {result.stderr}"
    assert "50.00 EUR" in result.stdout  # 250 - 200 realized gain


@pytest.mark.parametrize(
    ("year", "income_prefix", "tax_prefix"), [(2026, "Zeile 16 - ", "Zeile 43 - "), (2024, "", "")]
)
def test_cli_uses_only_verified_lines(year: int, income_prefix: str, tax_prefix: str) -> None:
    csv_content = f"""Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung
01-01-{year} 08:44:32;Dividende;US0000000001;90;-10;EUR
"""
    result = run_cli(csv_content, ["--no-details"])

    assert result.returncode == 0, result.stderr
    assert f"Anlage KAP ({income_prefix}Ausländische Kapitalerträge): 90.00 EUR" in result.stdout
    assert f"Anlage KAP ({tax_prefix}Anrechenbare ausländische Steuern)" in result.stdout
    if year == 2024:
        assert "Zeile " not in result.stdout


def test_output_details_accepts_integer_quantities_for_dividends_and_sales(tmp_path: Path) -> None:
    csv_content = """Datum;Transaktionen;ISIN;Anzahl;Nettobetrag;Währung
01-01-2025 08:44:32;Kauf;US0000000001;2;-100;EUR
02-01-2025 08:44:32;Dividende;US0000000001;2;10;EUR
03-01-2025 08:44:32;Verkauf;US0000000001;1;60;EUR
"""
    result = run_cli(csv_content, ["--output", str(tmp_path)])

    assert result.returncode == 0, result.stderr
    details = pl.read_csv(tmp_path / "details.csv", separator=";")
    assert details.select("Kategorie", "Anzahl").rows() == [("Dividende", 2.0), ("Aktienverkauf", 1.0)]


def test_csv_normalizes_both_amount_columns_after_100_plain_rows(tmp_path: Path) -> None:
    csv_content = (
        "Datum;Transaktionen;Nettobetrag;Kosten;Währung\n"
        + "01-01-2025 08:44:32;Dividende;10;0;EUR\n" * 100
        + "02-01-2025 08:44:32;Dividende;1'234.56;-1'000.25;EUR\n"
    )

    result = run_cli(csv_content, ["--output", str(tmp_path), "--no-details"])

    assert result.returncode == 0, result.stderr
    details = pl.read_csv(tmp_path / "details.csv", separator=";")
    assert details.select("Nettobetrag", "Kosten", "Bruttobetrag_EUR").row(-1) == pytest.approx(
        (1234.56, -1000.25, 1234.56)
    )


@pytest.mark.parametrize("future_amount", ["20.00", "ungültig"])
def test_selected_year_ignores_later_csv_rows_before_validation(future_amount: str) -> None:
    csv_content = f"""Datum;Transaktionen;ISIN;Anzahl;Nettobetrag;Kosten;Währung
01-01-2026 08:44:32;Verkauf;GB0000000001;1;{future_amount};0;GBP
01-01-2025 08:44:32;Dividende;US0000000001;1;10;0;EUR
"""

    result = run_cli(csv_content, ["--tax-year", "2025", "--no-details"])

    assert result.returncode == 0, result.stderr
    assert "Zeile 19 - Ausländische Kapitalerträge): 10.00 EUR" in result.stdout


@pytest.mark.parametrize("future_quantity", ["1.5", "ungültig"])
def test_selected_year_ignores_later_sale_quantities_after_100_rows(future_quantity: str) -> None:
    csv_content = (
        "Datum;Transaktionen;ISIN;Anzahl;Nettobetrag;Währung\n"
        + "01-01-2025 08:44:32;Dividende;US0000000001;1;10;EUR\n" * 100
        + f"01-01-2026 08:44:32;Verkauf;US0000000001;{future_quantity};20;EUR\n"
        + "02-01-2025 08:44:32;Kauf;US0000000001;3;-30;EUR\n"
        + "03-01-2025 08:44:32;Verkauf;US0000000001;1.5;20;EUR\n"
    )

    result = run_cli(csv_content, ["--tax-year", "2025", "--no-details"])

    assert result.returncode == 0, result.stderr
    assert "Zeile 19 - Ausländische Kapitalerträge): 1005.00 EUR" in result.stdout


def test_selected_year_keeps_original_csv_line_in_validation_errors() -> None:
    csv_content = """Datum;Transaktionen;Nettobetrag;Währung
01-01-2026 08:44:32;Dividende;20;GBP
01-01-2025 08:44:32;Dividende;ungültig;EUR
"""

    result = run_cli(csv_content, ["--tax-year", "2025", "--no-details"])

    assert result.returncode != 0
    assert "Zeile 3: 'ungültig'" in result.stderr
