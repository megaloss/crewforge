"""Backward-compatible entry point: `python app.py` (same as `uv run devteam`)."""

from devteam.cli import main

if __name__ == "__main__":
    main()
