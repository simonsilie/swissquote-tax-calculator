from dataclasses import replace
from decimal import Decimal

import pytest

from taxes.presenter import Metric, build_details_view, build_results_view
from taxes.withholding_tax import WithholdingTaxSummary
from tests.result_helpers import sample_result


def test_results_view_formats_the_summary_sections() -> None:
    # Arrange
    result = sample_result()

    # Act
    view = build_results_view(result)

    # Assert
    assert view.tax_year == 2025
    assert [(metric.label, metric.value) for metric in view.dividend_metrics] == [
        ("Zeile 18 - Inländisch ohne Steuerabzug", "0.00 EUR"),
        ("Ausländische Dividenden", "50.00 EUR"),
        ("Anlage KAP-INV - Fonds/ETFs", "0.00 EUR"),
    ]
    assert (view.interest_metric.label, view.interest_metric.value) == ("Ausländische Zinsen", "0.00 EUR")
    assert [(metric.label, metric.value) for metric in view.stock_metrics] == [
        ("Zeile 20 - Aktiengewinne", "0.00 EUR"),
        ("Zeile 23 - Aktienverluste", "0.00 EUR"),
        ("Summe", "0.00 EUR"),
    ]


def test_results_view_formats_the_withholding_tax_sections() -> None:
    # Arrange
    result = sample_result()

    # Act
    withholding = build_results_view(result).withholding_tax

    # Assert
    assert withholding is not None
    assert (withholding.creditable_metric.label, withholding.creditable_metric.value) == (
        "Zeile 41 - Anrechenbare ausländische Quellensteuer",
        "7.50 EUR",
    )
    assert withholding.country_breakdown == (("US", "7.50 EUR"),)
    assert [(metric.label, metric.value) for metric in withholding.split_metrics] == [
        ("Davon Dividenden", "7.50 EUR"),
        ("Davon Zinsen", "0.00 EUR"),
    ]
    assert [(metric.label, metric.value) for metric in withholding.credit_metrics] == [
        ("Zeile 37 - Kapitalertragsteuer", "0.00 EUR"),
        ("Zeile 38 - Soli", "0.00 EUR"),
        ("Summe dt. KapSt + Soli", "0.00 EUR"),
    ]
    assert withholding.excess_note is None
    assert withholding.swiss_refund_note is None
    assert withholding.unclassified_note is None


def test_results_view_omits_the_withholding_section_without_tax_data() -> None:
    """No tax column and no standalone bookings means sections 3 and 4 stay hidden."""
    # Arrange
    result = sample_result(with_tax=False)

    # Act
    view = build_results_view(result)

    # Assert
    assert view.withholding_tax is None
    assert view.dividend_metrics[0].value == "100.00 EUR"


def test_results_view_warns_about_unclassified_withholding_tax() -> None:
    result = sample_result()
    result = replace(result, standalone_tax_summary=WithholdingTaxSummary(unclassified=Decimal("14.29")))

    withholding = build_results_view(result, round_amount=True).withholding_tax

    assert withholding is not None
    assert withholding.unclassified_note == (
        "Ungeklärte Kosten oder Quellensteuer (fehlende ISIN-Regel oder fehlender Bruttobetrag): 14 EUR"
    )


def test_results_view_notes_swiss_refund_and_excess() -> None:
    """CH tax beyond the 15% DBA cap becomes excess plus a Swiss refund note."""
    # Arrange
    result = sample_result(swiss=True)

    # Act
    withholding = build_results_view(result).withholding_tax

    # Assert
    assert withholding is not None
    assert withholding.excess_note == "Nicht anrechenbarer Steuerüberhang: 20.00 EUR"
    assert withholding.swiss_refund_note == "Schweizer Verrechnungssteuer (separat rückforderbar): 20.00 EUR"
    assert withholding.country_breakdown == (("CH", "15.00 EUR"),)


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


def test_metric_is_a_plain_value_object() -> None:
    # Arrange
    label, value = "Zeile 19", "10.00 EUR"

    # Act
    metric = Metric(label, value)

    # Assert
    assert metric.label == "Zeile 19"
    assert metric.value == "10.00 EUR"


@pytest.mark.parametrize(
    ("year", "income_prefix", "tax_prefix"), [(2026, "Zeile 16 - ", "Zeile 43 - "), (2024, "", "")]
)
def test_results_view_uses_only_verified_lines(year: int, income_prefix: str, tax_prefix: str) -> None:
    result = replace(sample_result(), tax_year=year)

    view = build_results_view(result)

    assert view.foreign_income_metric == Metric(income_prefix + "Ausländische Kapitalerträge", "50.00 EUR")
    assert view.withholding_tax is not None
    assert view.withholding_tax.creditable_metric.label == tax_prefix + "Anrechenbare ausländische Quellensteuer"
