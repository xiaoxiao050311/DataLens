"""Native Windows loopback workbench launcher."""
import os
import sys

from .platform_support import require_native_windows


def main() -> int:
    require_native_windows()
    raw = os.environ.get("DATALENS_WEB_PORT", "8010")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 5 or not 1 <= int(raw) <= 65535:
        print("DATALENS_WEB_PORT must be an integer from 1 to 65535.", file=sys.stderr)
        return 2
    port = int(raw)

    import uvicorn

    print(f"DataLens: http://127.0.0.1:{port}", flush=True)
    uvicorn.run("datalens.web:app", host="127.0.0.1", port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
