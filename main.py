"""X Content Intelligence entry point.

    python main.py --help
"""

import sys


def _use_utf8_output() -> None:
    """Print post text, emoji and symbols safely on Windows terminals and pipes."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit(
            "Python 3.11+ is required. Activate the project's virtual environment first:\n"
            "    .\\.venv\\Scripts\\Activate.ps1"
        )
    _use_utf8_output()

    from src.cli import app

    app(prog_name="main.py")
