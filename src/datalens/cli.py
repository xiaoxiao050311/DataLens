"""Command-line entry point requiring an explicit SQLite database path."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from . import __version__
from .platform_support import require_native_windows


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="datalens",
        description="DataLens: ask a natural-language question about an explicit SQLite database.",
        epilog='Example: python -m datalens --database ./data.sqlite "Summarize the available data"',
    )
    parser.add_argument("question", help="The question to ask, in plain English.")
    parser.add_argument("--database", required=True, type=Path,
                        help="Path to the SQLite database to analyze (required).")
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Print only the final answer, hiding the step-by-step trace.",
    )
    parser.add_argument("--version", action="version", version=f"DataLens {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    require_native_windows()
    parser = build_parser()
    args = parser.parse_args(argv)
    database = args.database.expanduser().resolve()
    if not database.is_file():
        parser.error("SQLite database file does not exist: " + str(database))
    from .agent import extract_final_text, run_agent

    try:
        final_state = asyncio.run(run_agent(args.question, verbose=not args.quiet,
                                             db_path=database))
    except RuntimeError as exc:
        # Raised by create_llm_client when ANTHROPIC_API_KEY is missing.
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.quiet:
        print(extract_final_text(final_state))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
