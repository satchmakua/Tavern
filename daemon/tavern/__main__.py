"""Run the daemon as `python -m tavern`; see `tavern.main.cli` for the options."""

from .main import cli

if __name__ == "__main__":
    raise SystemExit(cli())
