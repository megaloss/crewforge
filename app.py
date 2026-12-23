"""Backward-compatible entry point: `python app.py` (same as `uv run crewforge`)."""

from crewforge.cli import main

if __name__ == "__main__":
    main()
