import os
import subprocess
import sys
import tempfile
from pathlib import Path


def run_cli(
    csv_content: str,
    arguments: list[str],
    environment: dict[str, str] | None = None,
    withholding_tax_rules: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the CLI offline with a fake PDF renderer in a disposable working directory and home."""
    with tempfile.TemporaryDirectory() as directory:
        working_directory = Path(directory)
        home_directory = working_directory / "home"
        home_directory.mkdir()
        csv_file = working_directory / "transactions.csv"
        csv_file.write_text(csv_content, encoding="latin1")
        environment_variables = {
            key: value for key, value in os.environ.items() if not key.startswith("SWISSQUOTE_TAX_")
        }
        root = Path(__file__).resolve().parents[1]
        environment_variables.update(
            PYTHONPATH=os.pathsep.join((str(root), str(root / "src"))),
            HOME=str(home_directory),
            XDG_CACHE_HOME=str(home_directory / ".cache"),
            XDG_CONFIG_HOME=str(home_directory / ".config"),
            SWISSQUOTE_TAX_OFFLINE="true",
        )
        if environment:
            environment_variables.update(environment)
        command_arguments = [sys.executable, "-m", "tests.cli_test_helpers", str(csv_file), *arguments]
        if withholding_tax_rules is not None:
            rules_file = working_directory / "withholding-tax-rules.toml"
            rules_file.write_text(withholding_tax_rules, encoding="utf-8")
        return subprocess.run(
            command_arguments,
            capture_output=True,
            text=True,
            cwd=working_directory,
            env=environment_variables,
            timeout=60,
        )


if __name__ == "__main__":
    from taxes.cli import main
    from tests.fakes import render_fake_pdf

    def failing_renderer(html: str) -> bytes:
        raise OSError("PDF renderer unavailable")

    main(pdf_renderer=failing_renderer if os.environ.get("SWISSQUOTE_TAX_TEST_PDF_FAILURE") else render_fake_pdf)
