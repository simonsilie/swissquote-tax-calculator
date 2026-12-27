from dataclasses import replace
from decimal import Decimal

import pytest

from taxes.presenter import Metric, build_details_view, build_results_view
from taxes.withholding_tax import WithholdingTaxSummary
from tests.result_helpers import sample_result


def test_results_view_formats_form_totals_and_breakdown() -> None:
    view = build_results_view(sample_result())

    assert view.tax_year == 2025
    assert view.kap == (
        Metric("Zeile 18 - Inländische Kapitalerträge ohne inländischen Steuerabzug", "0.00 EUR"),
        Metric("Zeile 19 - Ausländische Kapitalerträge", "50.00 EUR"),
        Metric("Zeile 20 - Aktiengewinne", "0.00 EUR"),
        Metric("Zeile 23 - Aktienverluste", "0.00 EUR"),
        Metric("Zeile 37 - Kapitalertragsteuer", "0.00 EUR"),
        Metric("Zeile 38 - Solidaritätszuschlag", "0.00 EUR"),
        Metric("Zeile 41 - Anrechenbare ausländische Quellensteuer", "7.50 EUR"),
    )
    assert view.country_breakdown == (("US", "7.50 EUR"),)
    assert Metric("Ausländische Dividenden", "50.00 EUR") in view.breakdown
    assert Metric("Ausländische Zinsen", "0.00 EUR") in view.breakdown
    assert Metric("Anrechenbare Quellensteuer auf Dividenden", "7.50 EUR") in view.breakdown
    assert Metric("Anrechenbare Quellensteuer auf Zinsen", "0.00 EUR") in view.breakdown
    assert not view.notes
    assert view.unclassified_note is None


def test_results_view_omits_the_withholding_section_without_tax_data() -> None:
    view = build_results_view(sample_result(with_tax=False))

    assert len(view.kap) == 4
    assert view.kap[0].value == "100.00 EUR"
    assert not any("Quellensteuer" in metric.label for metric in view.breakdown)


def test_results_view_warns_about_unclassified_withholding_tax() -> None:
    result = sample_result()
    result = replace(result, standalone_tax_summary=WithholdingTaxSummary(unclassified=Decimal("14.29")))

    view = build_results_view(result, round_amount=True)

    assert view.unclassified_note == (
        "Ungeklärte Kosten oder Quellensteuer (fehlende ISIN-Regel oder fehlender Bruttobetrag): 14 EUR"
    )


def test_results_view_notes_swiss_refund_and_excess() -> None:
    """CH tax beyond the 15% DBA cap becomes excess plus a Swiss refund note."""
    # Arrange
    result = sample_result(swiss=True)

    # Act
    view = build_results_view(result)

    assert view.notes == (
        "Nicht anrechenbarer Steuerüberhang: 20.00 EUR",
        "Schweizer Verrechnungssteuer (separat über eF85 rückforderbar): 20.00 EUR",
    )
    assert view.country_breakdown == (("CH", "15.00 EUR"),)


def test_details_view_slices_columns_and_formats_totals() -> None:
    # Arrange
    result = sample_result()

    # Act
    view = build_details_view(result)
    rounded_view = build_details_view(result, round_amount=True)

    # Assert
    assert [tab.title for tab in view.tabs] == ["Dividenden", "Zinsen", "Quellensteuer-Buchungen", "Aktienverkäufe"]
    dividends, interest, standalone, sales = view.tabs

    assert dividends.total == "Summe: 50.00 EUR"
    assert rounded_view.tabs[0].total == "Summe: 50 EUR"
    assert "Formular" in dividends.transactions.columns
    assert "Transaktionen" not in dividends.transactions.columns
    assert list(dividends.transactions.columns) == [
        "Datum",
        "Name",
        "Nettobetrag",
        "Währung",
        "Nettobetrag_EUR",
        "Bruttobetrag_EUR",
        "Kosten",
        "Quellensteuer_EUR",
        "Formular",
        "Quellenstaat",
        "Steuerbehandlung",
        "Anrechenbare_Quellensteuer_EUR",
        "Nicht_anrechenbare_Quellensteuer_EUR",
        "Inlaendische_Kapitalertragsteuer_EUR",
        "Solidaritaetszuschlag_EUR",
        "Nicht_klassifizierte_Steuer_EUR",
    ]

    assert interest.transactions.is_empty()
    assert interest.total is None
    assert standalone.transactions.is_empty()
    assert standalone.total is None

    assert sales.transactions.is_empty()
    assert sales.total is None
    assert list(sales.transactions.columns) == [
        "Datum",
        "ISIN",
        "Anzahl",
        "Verkaufserloes_EUR",
        "Anschaffungskosten_EUR",
        "Gewinn_Verlust_EUR",
    ]


@pytest.mark.parametrize(
    ("year", "income_prefix", "tax_prefix"), [(2026, "Zeile 16 - ", "Zeile 43 - "), (2024, "", "")]
)
def test_results_view_uses_only_verified_lines(year: int, income_prefix: str, tax_prefix: str) -> None:
    result = replace(sample_result(), tax_year=year)

    view = build_results_view(result)

    assert Metric(income_prefix + "Ausländische Kapitalerträge", "50.00 EUR") in view.kap
    assert Metric(tax_prefix + "Anrechenbare ausländische Quellensteuer", "7.50 EUR") in view.kap
