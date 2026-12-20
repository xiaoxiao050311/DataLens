"""Build and verify a native Windows DataLens Wheel without retagging it."""
import argparse
from email import policy
from email.parser import BytesParser
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import tomllib
from zipfile import ZipFile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel-dir", type=Path, default=Path("dist"),
                        help="Destination directory (must not contain the same Wheel).")
    parser.add_argument("--offline", action="store_true",
                        help="Use preinstalled build tools; do not access a package index.")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("DataLens Wheels are built on native Windows only.")
    platform = sysconfig.get_platform().replace("-", "_").lower()
    if platform not in {"win32", "win_amd64", "win_arm64"}:
        parser.error(f"Unsupported Windows Wheel target: {platform}")
    repo = Path(__file__).resolve().parents[1]
    with (repo / "pyproject.toml").open("rb") as original:
        version = tomllib.load(original)["project"]["version"]
    tag = f"py3-none-{platform}"
    name = f"datalens_agent-{version}-{tag}.whl"
    out = args.wheel_dir.resolve()
    target = out / name
    if target.exists() or target.is_symlink():
        parser.error(f"Refusing to replace an existing Wheel: {target}")
    with TemporaryDirectory(prefix="datalens-wheel-") as tmp:
        scratch = Path(tmp)
        command = [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check",
                   "wheel", "--no-deps", "--wheel-dir", str(scratch)]
        env = dict(os.environ)
        if args.offline:
            command.extend(["--no-index", "--no-build-isolation"])
            env["PIP_CONFIG_FILE"] = os.devnull
        command.append(str(repo))
        process = subprocess.run(command, cwd=repo, env=env, check=False)
        if process.returncode:
            return process.returncode
        built = list(scratch.glob("*.whl"))
        if len(built) != 1 or built[0].name != name:
            raise RuntimeError(f"Expected one native Windows Wheel named {name}; got {built}")
        with ZipFile(built[0]) as wheel:
            metadata, = (item for item in wheel.namelist() if item.endswith(".dist-info/WHEEL"))
            fields = BytesParser(policy=policy.default).parsebytes(wheel.read(metadata))
            if fields.get_all("Tag") != [tag] or fields.get("Root-Is-Purelib") != "true":
                raise RuntimeError("Wheel internals do not match its Windows platform tag.")
        out.mkdir(parents=True, exist_ok=True)
        with built[0].open("rb") as src, target.open("xb") as dest:
            try:
                shutil.copyfileobj(src, dest)
            except OSError:
                dest.close()
                target.unlink()
                raise
    print(f"Verified Windows Wheel: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
