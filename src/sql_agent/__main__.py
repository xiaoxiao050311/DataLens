"""Allows `python -m sql_agent "question"`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
