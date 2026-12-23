import os
from pathlib import Path
import subprocess
import sys

import pytest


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
