from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from taxes.elster_export import export_elster_mapping, summary_downloads
from taxes.presenter import build_details_view, build_results_view
from taxes.result import FundDistributionSummary
from taxes.service import TaxConfig, calculate_taxes
from taxes.withholding_tax import WithholdingTaxSummary
from tests.fakes import FakeFXRateFetcher, write_fake_pdf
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
        (200, 50, 150, -30, False, "370.00", "150.00", "30.00"),
        (0, 0, 0, -30, False, "-30.00", "0.00", "30.00"),
    ],
)
def test_zeile_19_matches_results_view(
    tmp_path: Path,
    dividends: int,
    interest: int,
    gains: int,
    losses: int,
    round_amount: bool,
    expected_total: str,
    expected_gains: str,
    expected_losses: str,
) -> None:
    result = sample_result()
    result = replace(
        result,
        dividends=replace(result.dividends, total_foreign_shares=Decimal(dividends)),
        interest=replace(result.interest, total=Decimal(interest)),
        stock_sales=replace(result.stock_sales, gains=Decimal(gains), losses=Decimal(losses)),
    )

    content = export_elster_mapping(tmp_path, result, round_amount=round_amount, pdf_renderer=write_fake_pdf).read_text(
        encoding="utf-8"
    )
    view = build_results_view(result, round_amount=round_amount)

    assert view.stock_metrics[-1].value == f"{gains + losses:.2f} EUR"
    assert view.foreign_income_metric.value == f"{expected_total} EUR"
    assert f"| Anlage KAP | 19 | Ausländische Kapitalerträge | {expected_total} EUR |" in content
    assert f"| Anlage KAP | 20 | Aktiengewinne | {expected_gains} EUR |" in content
    assert f"| Anlage KAP | 23 | Aktienverluste | {expected_losses} EUR |" in content


@pytest.mark.parametrize(
    "transactions",
    [
        "03-01-2025 09:00:00;Dividende;US0000000001;;0.50;EUR\n",
        (
            "01-01-2025 09:00:00;Kauf;US0000000001;2;-20.00;EUR\n"
            "02-01-2025 09:00:00;Verkauf;US0000000001;1;12.12;EUR\n"
            "03-01-2025 09:00:00;Verkauf;US0000000001;1;8.37;EUR\n"
            "04-01-2025 09:00:00;Dividende;US0000000001;;0.01;EUR\n"
        ),
    ],
    ids=["dividend", "dividend-and-stock-sales"],
)
def test_half_euro_rounds_identically_for_equivalent_csv_totals(tmp_path: Path, transactions: str) -> None:
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text("Datum;Transaktionen;ISIN;Anzahl;Nettobetrag;Währung\n" + transactions, encoding="latin1")

    result = calculate_taxes(TaxConfig(csv_file=csv_file, fx_fetcher=FakeFXRateFetcher({"EUR": 1.0})))
    view = build_results_view(result, round_amount=True)
    content = export_elster_mapping(tmp_path, result, round_amount=True, pdf_renderer=write_fake_pdf).read_text(
        encoding="utf-8"
    )

    assert result.foreign_capital_income == Decimal("0.50")
    assert view.foreign_income_metric.value == "0 EUR"
    assert "| Anlage KAP | 19 | Ausländische Kapitalerträge | 0 EUR |" in content


@pytest.mark.parametrize(
    ("single_amount", "split_amount", "count", "round_amount", "exact_total", "expected"),
    [
        ("0.60", "0.20", 3, True, "0.50", "0 EUR"),
        ("0.09", "0.01", 9, False, "0.075", "0.08 EUR"),
        ("0.600000000003", "0.200000000001", 3, True, "0.5000000000025", "1 EUR"),
        ("0.089999999991", "0.009999999999", 9, False, "0.0749999999925", "0.07 EUR"),
    ],
)
def test_fx_income_rounds_equally_for_single_and_split_bookings(
    tmp_path: Path,
    single_amount: str,
    split_amount: str,
    count: int,
    round_amount: bool,
    exact_total: str,
    expected: str,
) -> None:
    csv_file = tmp_path / "transactions.csv"
    config = TaxConfig(csv_file=csv_file, fx_fetcher=FakeFXRateFetcher({"USD": 1.2}))

    for amounts in ([single_amount], [split_amount] * count):
        rows = [f"03-01-2025 09:00:00;Dividende;US0000000001;{amount};USD\n" for amount in amounts]
        csv_file.write_text("Datum;Transaktionen;ISIN;Nettobetrag;Währung\n" + "".join(rows), encoding="latin1")

        result = calculate_taxes(config)
        view = build_results_view(result, round_amount=round_amount)
        details = build_details_view(result, round_amount=round_amount)
        content = export_elster_mapping(
            tmp_path, result, round_amount=round_amount, pdf_renderer=write_fake_pdf
        ).read_text(encoding="utf-8")

        assert result.foreign_capital_income == Decimal(exact_total)
        assert view.foreign_income_metric.value == expected
        assert details.tabs[0].total == f"Summe: {expected}"
        assert f"| Anlage KAP | 19 | Ausländische Kapitalerträge | {expected} |" in content


@pytest.mark.parametrize("year", [2025, 2026, 2024])
def test_report_uses_verified_form_lines_and_gross_fund_distributions(tmp_path: Path, year: int) -> None:
    result = sample_result()
    result = replace(
        result,
        tax_year=year,
        dividends=replace(
            result.dividends,
            total_domestic_shares=Decimal("100.0"),
            total_foreign_shares=Decimal("200.0"),
            fund_distributions={
                "equity": FundDistributionSummary(Decimal("100.0"), 0.30),
                "mixed": FundDistributionSummary(Decimal("50.0"), 0.15),
                "real_estate": FundDistributionSummary(Decimal("60.0"), 0.60),
                "foreign_real_estate": FundDistributionSummary(Decimal("70.0"), 0.80),
                "other": FundDistributionSummary(Decimal("80.0"), 0.0),
            },
        ),
        interest=replace(
            result.interest,
            total=Decimal("50.0"),
            tax_summary=WithholdingTaxSummary(
                foreign_creditable=Decimal("7.50"),
                foreign_creditable_by_country=(("US", Decimal("7.50")),),
            ),
        ),
        stock_sales=replace(result.stock_sales, gains=Decimal("150.0"), losses=Decimal("-30.0")),
        standalone_tax_summary=WithholdingTaxSummary(
            domestic=Decimal("10.55"),
            domestic_capital_gains_tax=Decimal("10.0"),
            domestic_solidarity_surcharge=Decimal("0.55"),
        ),
    )
    md_path = export_elster_mapping(tmp_path, result, round_amount=True, pdf_renderer=write_fake_pdf)

    content = md_path.read_text(encoding="utf-8")

    # Verify real UTF-8 characters are present
    assert "—" in content
    assert "Kapitalerträge" in content
    assert "Ausschüttungen" in content
    assert "Zeile 12" not in content
    assert "Bruttoausschüttungen insgesamt: 360 EUR" in content
    assert "| Anrechenbare ausl. Quellensteuer | 15 EUR |" in content
    assert "| Kapitalertragsteuer | 10 EUR |" in content
    assert "| Solidaritätszuschlag | 1 EUR |" in content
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


def test_domestic_tax_on_interest_is_included_in_zeile_7(tmp_path: Path) -> None:
    csv_path = tmp_path / "transactions.csv"
    csv_path.write_text(
        "Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung\n"
        "01-03-2025 09:00:00;Zinsen auf Einlagen;DE0007164600;73.625;-26.375;EUR\n"
        "01-03-2025 09:00:00;Dividende;DE0007164600;73.625;-26.375;EUR\n"
        "01-03-2025 09:00:00;Zinsen auf Einlagen;;10.00;0.00;EUR\n",
        encoding="latin1",
    )
    rule_path = tmp_path / "rules.toml"
    rule_path.write_text(
        '[[security]]\nisin = "DE0007164600"\nsource_country = "DE"\n'
        'tax_treatment = "domestic"\nmax_creditable_rate = 0.0\n',
        encoding="utf-8",
    )

    result = calculate_taxes(
        TaxConfig(csv_path, withholding_tax_rules_path=rule_path, fx_fetcher=FakeFXRateFetcher({}))
    )
    content = export_elster_mapping(tmp_path, result, round_amount=False, pdf_renderer=write_fake_pdf).read_text(
        encoding="utf-8"
    )
    view = build_results_view(result, round_amount=False)

    assert "| Anlage KAP | 7 | Kapitalerträge mit inländischem Steuerabzug | 200.00 EUR |" in content
    assert "| Anlage KAP | 19 | Ausländische Kapitalerträge | 10.00 EUR |" in content
    assert result.withholding_tax_summary.domestic_capital_gains_tax == 50
    assert view.interest_metric.value == "10.00 EUR"
    assert view.domestic_interest_metric is not None
    assert view.domestic_interest_metric.value == "100.00 EUR"


def test_overlapping_downloads_keep_markdown_and_pdf_together() -> None:
    first = sample_result()
    second = replace(sample_result(swiss=True), tax_year=2026)
    barrier = Barrier(2)

    def overlapping_renderer(html: str, path: Path) -> None:
        barrier.wait(timeout=10)
        write_fake_pdf(html, path)
        barrier.wait(timeout=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_export = pool.submit(summary_downloads, first, round_amount=True, pdf_renderer=overlapping_renderer)
        second_export = pool.submit(summary_downloads, second, pdf_renderer=overlapping_renderer)
        first_downloads = first_export.result(timeout=20)
        second_downloads = second_export.result(timeout=20)

    for downloads, own_year, own_amount, other_year, other_amount in (
        (first_downloads, b"2025", b"8 EUR", b"2026", b"15.00 EUR"),
        (second_downloads, b"2026", b"15.00 EUR", b"2025", b"8 EUR"),
    ):
        for document in downloads:
            assert b"Steuerjahr " + own_year in document
            assert b"Steuerjahr " + other_year not in document
            assert own_amount in document
            assert other_amount not in document
        assert downloads[1].startswith(b"%PDF-FAKE")
