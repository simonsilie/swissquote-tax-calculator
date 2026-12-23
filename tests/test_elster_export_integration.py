from pathlib import Path

import polars as pl
import pytest
from taxes.elster_export import export_elster_mapping
from taxes.withholding_tax import WithholdingTaxSummary
from tests.fakes import write_fake_pdf


@pytest.mark.parametrize("error", [RuntimeError("renderer failed"), OSError("disk full")])
def test_pdf_failure_propagates_to_export_caller(tmp_path: Path, error: Exception) -> None:
    # Arrange
    def failing_renderer(html_content: str, pdf_path: Path) -> None:
        raise error

    # Act
    with pytest.raises(type(error)) as caught:
        export_elster_mapping(
            output_dir=tmp_path,
            tax_year=2025,
            total_domestic_share_dividends=0.0,
            total_foreign_share_dividends=0.0,
            total_interest=0.0,
            total_fund_dividends=0.0,
            withholding_tax_summary=WithholdingTaxSummary(),
            stock_gains=0.0,
            stock_losses=0.0,
            fund_dividends=pl.DataFrame(schema={"Formular": pl.String, "Fundart": pl.String}),
            round_amount=False,
            pdf_renderer=failing_renderer,
        )

    # Assert
    assert caught.value is error


@pytest.mark.parametrize(
    ("dividends", "interest", "gains", "expected_total"),
    [(200.0, 50.0, 150.0, "370.00"), (0.0, 0.0, 0.0, "-30.00")],
)
def test_zeile_19_includes_gains_and_losses(
    tmp_path: Path, dividends: float, interest: float, gains: float, expected_total: str
) -> None:
    md_path = export_elster_mapping(
        output_dir=tmp_path,
        tax_year=2025,
        total_domestic_share_dividends=0.0,
        total_foreign_share_dividends=dividends,
        total_interest=interest,
        total_fund_dividends=0.0,
        withholding_tax_summary=WithholdingTaxSummary(),
        stock_gains=gains,
        stock_losses=-30.0,
        fund_dividends=pl.DataFrame(schema={"Formular": pl.String, "Fundart": pl.String}),
        round_amount=False,
        pdf_renderer=write_fake_pdf,
    )

    content = md_path.read_text(encoding="utf-8")
    assert f"| Anlage KAP | 19 | Ausländische Kapitalerträge | {expected_total} EUR |" in content
    assert f"| Anlage KAP | 20 | Aktiengewinne | {gains:.2f} EUR |" in content
    assert "| Anlage KAP | 23 | Aktienverluste | 30.00 EUR |" in content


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

    fund_df = pl.DataFrame(
        {
            "Formular": ["Anlage KAP-INV"] * 6,
            "Fundart": ["equity", "mixed", "mixed", "real_estate", "foreign_real_estate", "other"],
            "Bruttobetrag_EUR": [100.0, 30.0, 20.0, 60.0, 70.0, 80.0],
        }
    )

    md_path = export_elster_mapping(
        output_dir=tmp_path,
        tax_year=year,
        total_domestic_share_dividends=100.0,
        total_foreign_share_dividends=200.0,
        total_interest=50.0,
        total_fund_dividends=360.0,
        withholding_tax_summary=summary,
        stock_gains=150.0,
        stock_losses=-30.0,
        fund_dividends=fund_df,
        round_amount=True,
        pdf_renderer=write_fake_pdf,
    )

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
        assert "| Anlage KAP-INV | 4 | Aktienfonds | 100 EUR |" in content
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
