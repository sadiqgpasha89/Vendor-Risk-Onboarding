"""Dependency audit with a reviewed, expiring exception list: python -m tools.audit [requirements.txt]

Without an argument it audits the packages installed in the current environment (except this project).
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import date, timedelta
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCEPTIONS = ROOT / "security" / "pip-audit-exceptions.txt"
MAX_DAYS = 90


def load_exceptions(text: str, today: date) -> list[str]:
    ids = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(maxsplit=3)
        if len(parts) < 4:
            raise ValueError(f"line {n}: need '<id> <expiry> <owner> <reason>'")
        expiry = date.fromisoformat(parts[1])
        if expiry < today:
            raise ValueError(f"line {n}: exception {parts[0]} expired on {expiry}")
        if expiry > today + timedelta(days=MAX_DAYS):
            raise ValueError(f"line {n}: exception {parts[0]} expires more than {MAX_DAYS} days ahead")
        ids.append(parts[0])
    return ids


def installed() -> str:
    return "".join(sorted({f"{d.metadata['Name']}=={d.version}\n" for d in metadata.distributions() if d.metadata["Name"] != "vro-agents"}))


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        ids = load_exceptions(EXCEPTIONS.read_text(), date.today())
    except ValueError as e:
        print(f"audit exceptions invalid: {e}")
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(argv[0]) if argv else Path(tmp) / "installed.txt"
        if not argv:
            req.write_text(installed())
        cmd = [sys.executable, "-m", "pip_audit", "--strict", "--no-deps", "--disable-pip", "-r", str(req)]
        for i in ids:
            cmd += ["--ignore-vuln", i]
        return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
