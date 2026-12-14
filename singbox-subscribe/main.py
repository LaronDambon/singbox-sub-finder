#!/usr/bin/env python3
"""Совместимый запуск команды python -m pipeline run."""

from __future__ import annotations

import sys

from pipeline.__main__ import main as pipeline_main


def main(argv: list[str] | None = None) -> int:
    return pipeline_main(["run", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    raise SystemExit(main())
