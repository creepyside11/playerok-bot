"""BotHost's generated Dockerfile installs each non-comment line separately."""
from pathlib import Path

from packaging.requirements import Requirement


def test_each_dependency_is_valid_as_single_pip_argument():
    requirements = Path(__file__).resolve().parents[1] / "requirements.txt"
    for raw in requirements.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        Requirement(line)
