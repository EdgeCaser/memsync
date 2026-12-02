from __future__ import annotations

import subprocess
import sys


def test_python_dash_m_memsync_prints_version():
    # --version exits before any command runs, so no LLM backend is touched.
    result = subprocess.run(
        [sys.executable, "-m", "memsync", "--version"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert "memsync" in (result.stdout + result.stderr)
