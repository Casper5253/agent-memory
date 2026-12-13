"""Run the full test suite and the shared test-quality gate."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(command) -> int:
    if isinstance(command, str):
        return subprocess.call(command, cwd=ROOT, shell=True)
    return subprocess.call(command, cwd=ROOT)


def main() -> int:
    status = run([sys.executable, "-m", "pytest", "tests", "-p", "no:cacheprovider",
                  "--basetemp=.audit/tmp/pytest", "-q"])
    if status != 0:
        return status
    return run("hx test-quality")


if __name__ == "__main__":
    sys.exit(main())
