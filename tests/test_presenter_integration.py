from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from pathlib import Path

import pytest

from taxes import fx_rates
from taxes.presenter import calculate, export_summary, summary_downloads
from tests.fakes import write_fake_pdf
from tests.result_helpers import sample_result


def test_calculate_passes_the_selected_tax_year_to_the_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: exercise the app wrapper with a real CSV and an isolated cache path.
    csv_file = tmp_path / "transactions.csv"
    csv_file.write_text(
        "Datum;Transaktionen;Name;ISIN;Nettobetrag;Währung\n"
        "31-12-2024 15:57:09;Dividende;DE Aktie;DE0000000001;70.00;EUR\n"
        "31-12-2025 15:57:09;Dividende;DE Aktie;DE0000000001;100.00;EUR\n",
        encoding="latin1",
    )
    monkeypatch.setattr(fx_rates, "CACHE_FILE", tmp_path / "fx_rates.json")

    # Act
    result = calculate(csv_file, tax_year=2025)

    # Assert
    assert result.tax_year == 2025
    assert result.dividends.total_domestic_shares == pytest.approx(100.0)


def test_export_summary_writes_the_elster_markdown(tmp_path: Path) -> None:
    # Arrange
    result = sample_result()
    output_dir = tmp_path / "output"

    # Act
    md_path = export_summary(result, output_dir, pdf_renderer=write_fake_pdf)

    # Assert
    assert md_path == output_dir / "tax_summary_elster.md"
    content = md_path.read_text(encoding="utf-8")
    assert "Steuerjahr 2025" in content
    assert "7.50 EUR" in content
    assert md_path.with_suffix(".pdf").read_bytes().startswith(b"%PDF-FAKE\n")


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
