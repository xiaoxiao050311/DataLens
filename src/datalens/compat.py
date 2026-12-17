"""Configuration for explicitly selected database paths."""
import os

DATABASE_ENV = "DATALENS_DB"


def configured_database_path() -> str | None:
    return os.environ.get(DATABASE_ENV)
