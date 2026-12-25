"""Автоматические правки Ruff перед завершением хода Codex."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    result = {"continue": True}
    for args in (("format", "."), ("check", "--fix", ".")):
        command = [sys.executable, "-m", "ruff", *args]
        run = subprocess.run(
            command,
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if run.returncode:
            output = (run.stdout + run.stderr).strip()
            result["systemMessage"] = (
                f"Ruff {' '.join(args)}: код {run.returncode}.\n{output[-3000:]}"
            )
            break
    print(json.dumps(result))


if __name__ == "__main__":
    main()
