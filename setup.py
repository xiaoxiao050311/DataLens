"""Setuptools guarantees the actual Windows Wheel platform tag."""
import sys
import sysconfig

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel

_WINDOWS_TAGS = frozenset({"win32", "win_amd64", "win_arm64"})


class WindowsWheel(bdist_wheel):
    def finalize_options(self):
        if sys.platform != "win32":
            raise RuntimeError("Building a DataLens Wheel requires native Windows.")
        super().finalize_options()
        # Keep pure-Python install layout; get_tag still marks the Windows platform.

    def get_tag(self):
        platform = sysconfig.get_platform().replace("-", "_").lower()
        if platform not in _WINDOWS_TAGS:
            raise RuntimeError(f"Unsupported DataLens Wheel target: {platform}")
        supplied = (self.plat_name or "").replace("-", "_").lower()
        if self.plat_name_supplied and supplied != platform:
            raise RuntimeError("Cross-building a DataLens Windows Wheel is not supported.")
        # The product requires Windows, but ships no Python ABI-specific binaries.
        return "py3", "none", platform


setup(cmdclass={"bdist_wheel": WindowsWheel})
