"""Convenience module: ``python -m chamber_risk.replay``."""
import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main(["replay", *sys.argv[1:]]))
