import os
from pathlib import Path
import subprocess
import sys

import pytest
from streamlit.testing.v1 import AppTest

from taxes import app, elster_export, fx_rates
from taxes.result import Result
from taxes.service import TaxConfig
from tests.cli_test_helpers import run_cli
from tests.fakes import write_fake_pdf


CSV_CONTENT = "Datum;Transaktionen;Nettobetrag;Währung\n31-12-2025 15:57:09;Zinsen auf Einlagen;12.34;EUR\n".encode(
    "latin1"
)


@pytest.fixture
def calculator_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppTest:
    monkeypatch.setattr(fx_rates, "CACHE_FILE", tmp_path / "fx_rates.json")
    monkeypatch.setattr(elster_export, "_render_pdf", write_fake_pdf)
    test_app = AppTest.from_string("from taxes.app import main\nmain()", default_timeout=15).run()
    test_app.file_uploader[0].upload("transactions.csv", CSV_CONTENT, "text/csv").run()
    return test_app


@pytest.mark.parametrize("changed_input", ["file", "year", "removed"])
def test_app_hides_results_and_downloads_when_calculation_inputs_change(
    calculator_app: AppTest, changed_input: str
) -> None:
    calculator_app.button[0].click().run()
    calculator_app.checkbox[0].uncheck().run()
    assert not calculator_app.exception
    assert calculator_app.success[0].value == "Ergebnisse für Steuerjahr 2025"
    assert any(metric.value == "12.34 EUR" for metric in calculator_app.metric)
    assert len(calculator_app.download_button) == 2

    if changed_input == "file":
        calculator_app.file_uploader[0].set_value(
            ("transactions.csv", CSV_CONTENT.replace(b"12.34", b"56.78"), "text/csv")
        )
    elif changed_input == "year":
        calculator_app.number_input[0].set_value(2024)
    else:
        calculator_app.file_uploader[0].clear()
    calculator_app.run()

    assert not calculator_app.exception
    assert not calculator_app.success
    assert not calculator_app.metric
    assert not calculator_app.download_button


def test_app_removes_temporary_csv_and_clears_results_after_failure(
    calculator_app: AppTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    calculate = app.calculate_taxes
    uploaded_paths: list[Path] = []

    def calculate_then_fail(config: TaxConfig) -> Result:
        csv_path = config.csv_file
        assert csv_path.read_bytes() == CSV_CONTENT
        uploaded_paths.append(csv_path)
        if len(uploaded_paths) == 2:
            raise ValueError("Testfehler bei der Neuberechnung")
        return calculate(config)

    monkeypatch.setattr(app, "calculate_taxes", calculate_then_fail)
    calculator_app.button[0].click().run()
    assert calculator_app.success
    assert not uploaded_paths[0].parent.exists()

    calculator_app.button[0].click().run()

    assert not calculator_app.exception
    assert calculator_app.error[0].value == "Testfehler bei der Neuberechnung"
    assert not uploaded_paths[1].parent.exists()
    assert not calculator_app.success
    assert not calculator_app.download_button

    calculator_app.run()
    assert not calculator_app.success
    assert not calculator_app.download_button


@pytest.mark.parametrize("exit_code", [0, 7])
def test_app_launcher_preserves_streamlit_exit_code(tmp_path: Path, exit_code: int) -> None:
    # Arrange
    executable = tmp_path / "streamlit"
    executable.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
    executable.chmod(0o755)
    environment = {**os.environ, "PATH": str(tmp_path)}

    # Act
    result = subprocess.run(
        [sys.executable, "-c", "from taxes.app import run_app; run_app()"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )

    # Assert
    assert result.returncode == exit_code, result.stderr


def test_rate_failure_is_shown_without_a_traceback(calculator_app: AppTest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWISSQUOTE_TAX_OFFLINE", "true")
    calculator_app.file_uploader[0].set_value(("rates.csv", CSV_CONTENT.replace(b"EUR", b"GBP"), "text/csv"))

    calculator_app.button[0].click().run()

    assert not calculator_app.exception
    assert "Wechselkurs für GBP am 2025-12-31" in calculator_app.error[0].value
    assert not calculator_app.download_button


@pytest.mark.parametrize("rounded", [False, True])
def test_form_totals_agree_in_app_cli_and_export(calculator_app: AppTest, tmp_path: Path, rounded: bool) -> None:
    csv = """Datum;Transaktionen;ISIN;Nettobetrag;Kosten;Währung
01-03-2025 09:00:00;Zinsen auf Einlagen;DE0007164600;73.625;-26.375;EUR
01-03-2025 09:00:00;Dividende;DE0007164600;73.625;-26.375;EUR
01-03-2025 09:00:00;Zinsen auf Einlagen;;10.00;0.00;EUR
01-03-2025 09:00:00;Dividende;IE0000000001;50.50;0.00;EUR
"""
    rules = """[[security]]
isin = "DE0007164600"
source_country = "DE"
tax_treatment = "domestic"
max_creditable_rate = 0.0
[[security]]
isin = "IE0000000001"
source_country = "IE"
tax_treatment = "foreign"
max_creditable_rate = 0.0
instrument = "fund"
fund_type = "equity"
"""
    (tmp_path / "withholding-tax-rules.toml").write_text(rules)
    calculator_app.file_uploader[0].set_value(("mixed.csv", csv.encode("latin1"), "text/csv"))
    calculator_app.checkbox[0].set_value(rounded)
    args = ["--no-details", "--output", str(tmp_path)]
    if rounded:
        args.append("--round")

    calculator_app.button[0].click().run()
    cli = run_cli(csv, args, withholding_tax_rules=rules)

    assert not calculator_app.exception
    assert cli.returncode == 0, cli.stderr
    report = (tmp_path / "tax_summary_elster.md").read_text()
    rows = [line.strip("| ").split(" | ") for line in report.splitlines() if line.startswith("| Anlage")]
    assert len(rows) == 7
    metrics = [(metric.label, metric.value) for metric in calculator_app.metric]
    for label in ("Aktiengewinne", "Aktienverluste"):
        assert all(row[2] != label for row in rows)
        assert all(label not in title for title, _ in metrics)
        assert label not in cli.stdout
    for form, line, label, amount, *_ in rows:
        title = f"Zeile {line} - {label}"
        assert (title, amount) in metrics
        assert f"{form} ({title}): {amount}" in cli.stdout
    assert cli.stdout.count("Zeile 7 -") == 1
    assert [value for label, value in metrics if label.startswith("Zeile 7 -")] == [
        "200 EUR" if rounded else "200.00 EUR"
    ]
    assert ("Zinsen mit inländischem Steuerabzug", "100 EUR" if rounded else "100.00 EUR") in metrics
    assert ("Ausländische Zinsen", "10 EUR" if rounded else "10.00 EUR") in metrics
    assert ("Zeile 37 - Kapitalertragsteuer", "50 EUR" if rounded else "50.00 EUR") in metrics
