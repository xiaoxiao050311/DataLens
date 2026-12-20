"""Resolve the shared DataLens data directory without changing installation paths."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tomllib
from uuid import uuid4

DATA_DIRECTORY_ENV = "DATALENS_DATA_DIR"
_DATA_FILES = ("query_history.db", "query_history.db-wal", "query_history.db-shm", "model_settings.json")
_RESOURCE_DIRECTORIES = ("sources", "evaluation_sets", "evaluation_reports")


class DataDirectoryError(RuntimeError):
    """The selected working data directory could not be safely used."""


class LegacyDataDirectoryError(DataDirectoryError):
    """A previous Wheel data directory requires an explicit user choice."""


def _absolute(value: str, name: str) -> Path:
    try:
        if not value.strip():
            raise ValueError("empty")
        result = Path(value).expanduser()
        if not result.is_absolute():
            raise ValueError("not absolute")
        return result.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise DataDirectoryError(f"{name} 必须是绝对目录路径（可用 ~ 展开），当前值无效。") from exc


def _source_project(module_file: Path) -> Path | None:
    package = module_file.parent
    src = package.parent
    if package.name != "datalens" or src.name != "src":
        return None
    project_root = src.parent
    # Resolve from this module, not from cwd or the presence of .git. An
    # exported source tree and setuptools editable installs have this layout.
    try:
        with (project_root / "pyproject.toml").open("rb") as file:
            project = tomllib.load(file).get("project", {})
    except (OSError, ValueError):
        return None
    if isinstance(project, dict) and project.get("name") == "datalens-agent":
        return project_root
    return None


def _user_directory() -> Path:
    if sys.platform == "win32":
        return _absolute(os.environ.get("LOCALAPPDATA", ""), "LOCALAPPDATA") / "DataLens" / "data"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "DataLens" / "data"
    xdg = os.environ.get("XDG_DATA_HOME")
    # XDG defines relative paths as invalid, like an unset value.
    parent = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".local" / "share"
    return parent / "DataLens" / "data"


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _indirect(info: os.stat_result) -> bool:
    # On Windows an old data directory can be a junction rather than a symlink.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _contains_data(root: Path) -> bool:
    """Only inspect metadata within recognized data paths; don't load contents."""
    try:
        top = _stat(root)
        if top is None:
            return False
        if _indirect(top):
            return True
        if not stat.S_ISDIR(top.st_mode):
            return False
        for name in _DATA_FILES:
            info = _stat(root / name)
            if info is not None and (_indirect(info) or (stat.S_ISREG(info.st_mode) and info.st_size)):
                return True
        pending = [root / name for name in _RESOURCE_DIRECTORIES]
        while pending:
            path = pending.pop()
            info = _stat(path)
            if info is None:
                continue
            if _indirect(info):
                return True  # Don't traverse external links or junctions.
            if stat.S_ISDIR(info.st_mode):
                pending.extend(path.iterdir())
            elif stat.S_ISREG(info.st_mode) and info.st_size:
                return True
        return False
    except OSError as exc:
        raise DataDirectoryError(
            f"无法核对数据目录「{root}」。请明确设置 {DATA_DIRECTORY_ENV}，不要同时运行写入同一目录的实例。"
        ) from exc


def resolve_data_dir(*, prepare: bool = False) -> Path:
    """Select a workbench directory; create and check it only for a real launch."""
    override = os.environ.get(DATA_DIRECTORY_ENV)
    if override is not None:
        root = _absolute(override, DATA_DIRECTORY_ENV)
        selected = DATA_DIRECTORY_ENV
    else:
        module = Path(__file__).resolve()
        project = _source_project(module)
        if project is not None:
            root = project / "data"
            selected = "源码项目数据目录"
        else:
            root = _user_directory()
            selected = "默认用户数据目录"
            # This was the package-relative default before the independent data
            # directory. Never look for other environments or scan the disk.
            legacy = module.parents[2] / "data"
            try:
                same_directory = legacy.resolve() == root.resolve()
            except (OSError, RuntimeError) as exc:
                raise DataDirectoryError(
                    f"无法核对旧数据目录「{legacy}」与新目录「{root}」；请明确设置 {DATA_DIRECTORY_ENV}。"
                ) from exc
            if not same_directory and _contains_data(legacy):
                conflict = "新旧两处都有数据，请明确选择一个。" if _contains_data(root) else "未自动开启新的空工作区。"
                raise LegacyDataDirectoryError(
                    f"旧数据目录「{legacy}」已有数据；新默认目录为「{root}」。{conflict}"
                    f" 将 {DATA_DIRECTORY_ENV} 设置为旧目录的绝对路径可继续使用原数据。"
                    "请先退出旧实例，不要让两个实例同时写入同一数据目录。未迁移、复制或修改旧数据。"
                )
    if prepare:
        try:
            root.mkdir(parents=True, exist_ok=True)
            # Open one unique file exclusively. On Windows tempfile can
            # retry access-denied ACLs because os.access still reports writable.
            probe = root / f".datalens-write-{uuid4().hex}.tmp"
            fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.close(fd)
            finally:
                probe.unlink()
        except OSError as exc:
            raise DataDirectoryError(
                f"{selected}「{root}」不可写或不是目录；没有自动回退。请设置 {DATA_DIRECTORY_ENV} 为可写的绝对目录。"
            ) from exc
    return root
