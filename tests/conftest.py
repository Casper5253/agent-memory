import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    if hasattr(session.config, "workerinput"):
        return
    if not (ROOT / "tests/fixtures/knowledge/manifest.json").is_file():
        subprocess.run([sys.executable, "-I", str(ROOT / "tools/generate_knowledge_fixtures.py")], check=True, cwd=ROOT)
