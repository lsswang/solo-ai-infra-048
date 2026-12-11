#!/usr/bin/env python3
"""Convenience entry point for the complete three-part acceptance run."""
from chamber_risk.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["accept"]))
