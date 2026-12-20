"""Keep platform restrictions at DataLens startup boundaries."""

import sys


class UnsupportedPlatformError(RuntimeError):
    """The DataLens runtime is supported on native Windows only."""


def require_native_windows() -> None:
    if sys.platform != "win32":
        raise UnsupportedPlatformError("DataLens supports native Windows only.")
