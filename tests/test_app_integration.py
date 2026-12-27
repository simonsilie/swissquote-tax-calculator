import os
from pathlib import Path
import subprocess
import sys

import pytest
from streamlit.testing.v1 import AppTest

from taxes import app, elster_export, fx_rates
from taxes.result import Result
from taxes.service import TaxConfig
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
