from dataclasses import replace
from pathlib import Path

import pytest
from taxes.elster_export import export_elster_mapping
from taxes.presenter import build_results_view, export_summary
from taxes.result import FundDistributionSummary
from taxes.withholding_tax import WithholdingTaxSummary
from tests.fakes import write_fake_pdf
from tests.result_helpers import sample_result


@pytest.mark.parametrize("error", [RuntimeError("renderer failed"), OSError("disk full")])
def test_pdf_failure_propagates_to_export_caller(tmp_path: Path, error: Exception) -> None:
    # Arrange
    def failing_renderer(html_content: str, pdf_path: Path) -> None:
        raise error

    # Act
    with pytest.raises(type(error)) as caught:
        export_elster_mapping(tmp_path, sample_result(), pdf_renderer=failing_renderer)

    # Assert
    assert caught.value is error


@pytest.mark.parametrize(
    ("dividends", "interest", "gains", "losses", "round_amount", "expected_total", "expected_gains", "expected_losses"),
    [
        (200.0, 50.0, 150.0, -30.0, False, "370.00", "150.00", "30.00"),
        (0.0, 0.0, 0.0, -30.0, False, "-30.00", "0.00", "30.00"),
        (0.01, 0.0, 2.12, -1.63, True, "1", "2", "2"),
    ],
)
def test_zeile_19_matches_results_view(
    tmp_path: Path,
    dividends: float,
    interest: float,
    gains: float,
    losses: float,
    round_amount: bool,
    expected_total: str,
    expected_gains: str,
    expected_losses: str,
) -> None:
    result = sample_result()
    result = replace(
        result,
        config=replace(result.config, round_amount=round_amount),
        dividends=replace(result.dividends, total_foreign_shares=dividends),
        interest=replace(result.interest, total=interest),
        stock_sales=replace(result.stock_sales, total=gains + losses, gains=gains, losses=losses),
    )

    content = export_summary(result, tmp_path, pdf_renderer=write_fake_pdf).read_text(encoding="utf-8")
    view = build_results_view(result)

    assert view.foreign_income_metric.value == f"{expected_total} EUR"
    assert f"| Anlage KAP | 19 | Ausländische Kapitalerträge | {expected_total} EUR |" in content
    assert f"| Anlage KAP | 20 | Aktiengewinne | {expected_gains} EUR |" in content
    assert f"| Anlage KAP | 23 | Aktienverluste | {expected_losses} EUR |" in content


@pytest.mark.parametrize("year", [2025, 2026, 2024])
def test_report_uses_verified_form_lines_and_gross_fund_distributions(tmp_path: Path, year: int) -> None:
    summary = WithholdingTaxSummary(
        domestic_capital_gains_tax=10.0,
        domestic_solidarity_surcharge=0.55,
        foreign_creditable=15.0,
        foreign_excess=5.0,
        swiss_refundable=20.0,
        foreign_creditable_by_country=(("US", 15.0),),
    )

    result = sample_result()
    result = replace(
        result,
        tax_year=year,
        config=replace(result.config, round_amount=True),
        dividends=replace(
            result.dividends,
            total_domestic_shares=100.0,
            total_foreign_shares=200.0,
            total_funds=360.0,
            fund_distributions={
                "equity": FundDistributionSummary(100.0, 0.30, 70.0),
                "mixed": FundDistributionSummary(50.0, 0.15, 42.5),
                "real_estate": FundDistributionSummary(60.0, 0.60, 24.0),
                "foreign_real_estate": FundDistributionSummary(70.0, 0.80, 14.0),
                "other": FundDistributionSummary(80.0, 0.0, 80.0),
            },
        ),
        interest=replace(result.interest, total=50.0),
        stock_sales=replace(result.stock_sales, total=120.0, gains=150.0, losses=-30.0),
        withholding_tax_summary=summary,
    )
    md_path = export_elster_mapping(tmp_path, result, pdf_renderer=write_fake_pdf)

    content = md_path.read_text(encoding="utf-8")

    # Verify real UTF-8 characters are present
    assert "—" in content
    assert "Kapitalerträge" in content
    assert "Ausschüttungen" in content
    assert "Zeile 12" not in content
    assert "Bruttoausschüttungen insgesamt: 360 EUR" in content
    if year == 2024:
        assert "keine ELSTER-Formularzeilen geprüft" in content
        assert "| Anlage KAP | — | Ausländische Kapitalerträge | 370 EUR |" in content
        assert "| Anlage KAP-INV | — | Mischfonds | 50 EUR |" in content
        assert not any(line.split("|")[2].strip().isdigit() for line in content.splitlines() if "| Anlage" in line)
    else:
        expected = (18, 19, 20, 23, 37, 38, 41) if year == 2025 else (15, 16, 17, 19, 39, 40, 43)
        labels = (
            "Inländische Kapitalerträge ohne inländischen Steuerabzug",
            "Ausländische Kapitalerträge",
            "Aktiengewinne",
            "Aktienverluste",
            "Kapitalertragsteuer",
            "Solidaritätszuschlag",
            "Anrechenbare ausl. Quellensteuer",
        )
        for line, label in zip(expected, labels, strict=True):
            assert f"| Anlage KAP | {line} | {label} |" in content
        assert "| Anlage KAP-INV | 4 | Aktienfonds | 100 EUR | 30% | 70 EUR |" in content
        assert "| Anlage KAP-INV | 5 | Mischfonds | 50 EUR |" in content
        assert "| Anlage KAP-INV | 6 | Immobilienfonds | 60 EUR |" in content
        assert "| Anlage KAP-INV | 7 | Auslands-Immobilienfonds | 70 EUR |" in content
        assert "| Anlage KAP-INV | 8 | Sonstige Investmentfonds | 80 EUR |" in content

    # Verify no HTML entities remain
    assert "&mdash;" not in content
    assert "&uuml;" not in content
    assert "&auml;" not in content
    assert "&ouml;" not in content
    assert "&szlig;" not in content
    assert "&rarr;" not in content
    assert "&#220;" not in content
