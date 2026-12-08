import pytest

from sql_agent.cli import build_parser


def test_cli_requires_an_explicit_sqlite_database():
    parser = build_parser()
    with pytest.raises(SystemExit) as error:
        parser.parse_args(["Summarize the data"])
    assert error.value.code == 2

    args = parser.parse_args(["--database", "./records.sqlite", "Summarize the data"])
    assert str(args.database) == "records.sqlite"
    assert args.question == "Summarize the data"
