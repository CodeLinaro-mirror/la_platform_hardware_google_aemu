# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Dynamic sibling helpers for release staging and launcher linking."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import errno
import logging
import os
from pathlib import Path
import platform
import shlex

from lib.source_config import get_source_directory

LOGGER = logging.getLogger(__name__)
_WIN_ERROR_PRIVILEGE_NOT_HELD = 1314


def is_same_dir_target(src_dir: str, dst_dir: str) -> bool:
    """Returns True when `src_dir` and `dst_dir` resolve to the same directory."""
    try:
        return os.path.exists(dst_dir) and os.path.samefile(src_dir, dst_dir)
    except OSError:
        return os.path.abspath(src_dir) == os.path.abspath(dst_dir)


def symlink_already_targets(dest_path: str, release_bin: str) -> bool:
    """Returns True when `dest_path` is a symlink resolving to `release_bin`."""
    if not os.path.islink(dest_path):
        return False
    try:
        return Path(dest_path).resolve() == Path(release_bin).resolve()
    except (OSError, RuntimeError):
        return False


def is_directory_destination(dest_path: str) -> bool:
    """Returns True when `dest_path` names an existing non-symlink directory."""
    base = os.path.basename(dest_path)
    return base in ("", ".", "..") or (
        os.path.isdir(dest_path) and not os.path.islink(dest_path)
    )


def should_refresh_plugin(
    release_dir: str,
    refresh_plugin: bool,
    default_release_dir: Path,
) -> bool:
    """Skips refreshing the global plugin when staging into a non-default release root."""
    return (
        refresh_plugin
        and Path(release_dir).resolve() == default_release_dir.resolve()
    )


def stage_auxiliary_tools(
    source_dir: str | None,
    release_lib_dir: str,
    ident: object,
    ufs: object,
    release_copy: object,
    fs_ops: Mapping[str, Callable[..., object]],
    *,
    resolve_artifact_fn: Callable[..., str | None],
    resolve_source_fn: Callable[[str | None], str],
) -> None:
    """Stages built `advisor` and `crashreport` companion tools into `release_lib_dir`."""
    home_dir = getattr(ident, "home_dir", None)
    source_workspace = source_dir or get_source_directory(
        "emu-main-next", home_dir=home_dir
    )
    if not source_workspace or not os.path.exists(source_workspace):
        source_workspace = resolve_source_fn(source_dir)
    if not source_workspace:
        return

    exe_suffix = ".exe" if platform.system().lower() == "windows" else ""
    managed = bool(fs_ops["is_managed_path"](release_lib_dir, ufs))
    tools = (
        ("advisor", "@goldfish//emulator/crashreport/tool/advisor:advisor", True),
        ("crashreport", "@goldfish//emulator/crashreport/tool:crashreport", False),
    )
    for name, target, copy_runfiles in tools:
        src = resolve_artifact_fn(
            source_workspace, target=target, target_identity=ident
        )
        if not src or not os.path.exists(src):
            continue
        if managed:
            fs_ops["install_companion_binary"](
                src,
                release_lib_dir,
                f"{name}{exe_suffix}",
                user_fs=ufs,
                include_runfiles=copy_runfiles,
            )
        else:
            release_copy.stage_auxiliary_binary(  # type: ignore[attr-defined]
                src,
                release_lib_dir,
                f"{name}{exe_suffix}",
                copy_runfiles=copy_runfiles,
            )


def stage_release_tree(
    built_bin: str,
    release_dir: str,
    source_dir: str | None,
    ident: object,
    ufs: object,
    release_copy: object,
    fs_ops: Mapping[str, Callable[..., object]],
    *,
    copy_src_fn: Callable[..., None],
    resolve_artifact_fn: Callable[..., str | None],
    resolve_source_fn: Callable[[str | None], str],
    resolve_version_source_fn: Callable[..., str | None],
    write_version_fn: Callable[..., object],
) -> str:
    """Stages launcher, `lib/` tree, runfiles, resource monitor, companion tools, and version.json."""
    release_lib_dir = os.path.join(release_dir, "lib")
    fs_ops["ensure_managed_dir"](release_dir, ufs)
    fs_ops["ensure_managed_dir"](release_lib_dir, ufs)

    is_windows = platform.system().lower() == "windows"
    release_bin = os.path.join(
        release_dir, "emu-dev-cli.exe" if is_windows else "emu-dev-cli"
    )
    if (
        os.path.exists(built_bin)
        and not built_bin.endswith(".py")
        and not release_copy.is_same_file_target(built_bin, release_bin)  # type: ignore[attr-defined]
    ):
        if fs_ops["is_managed_path"](release_bin, ufs):
            fs_ops["safe_copy_file"](
                built_bin, release_bin, ufs, mode=None if is_windows else 0o755
            )
        else:
            release_copy.copy_executable(built_bin, release_bin)  # type: ignore[attr-defined]

    src_dir = resolve_source_fn(source_dir)
    copy_src_fn(src_dir, release_lib_dir, user_fs=ufs)
    if fs_ops["is_managed_path"](release_lib_dir, ufs):
        fs_ops["extract_built_runfiles"](built_bin, release_lib_dir, user_fs=ufs)
    else:
        release_copy.stage_launcher_runfiles(built_bin, release_lib_dir)  # type: ignore[attr-defined]
    fs_ops["copy_resource_monitor_to_release_lib"](
        src_dir,
        release_lib_dir,
        fs_ops["built_runfiles_candidates"](built_bin),
        copy_fn=lambda src, dst: fs_ops["safe_copy_file"](src, dst, ufs),
        mkdir_fn=lambda path: fs_ops["ensure_managed_dir"](path, ufs),
    )
    stage_auxiliary_tools(
        source_dir,
        release_lib_dir,
        ident,
        ufs,
        release_copy,
        fs_ops,
        resolve_artifact_fn=resolve_artifact_fn,
        resolve_source_fn=resolve_source_fn,
    )
    version_writer = (
        getattr(ufs, "atomic_write_text", None)
        if fs_ops["is_managed_path"](release_dir, ufs)
        else None
    )
    write_version_fn(
        release_dir,
        source_dir=resolve_version_source_fn(source_dir, target_identity=ident),
        text_writer=version_writer,
    )
    return release_bin


def link_launcher_destination(
    release_bin: str,
    dest_path: str,
    ufs: object,
    release_copy: object,
    fs_ops: Mapping[str, Callable[..., object]],
    *,
    symlink_fn: Callable[[str, str], object] = os.symlink,
) -> None:
    """Links `dest_path` to `release_bin`, copying on EPERM/WinError 1314; re-raises EACCES.

    On `UserHomeFs`-managed paths, invokes `safe_symlink` directly without pre-unlinking so
    `UserHomeFs.create_symlink` preserves crash-atomic sibling replacement.
    """
    if is_directory_destination(dest_path):
        raise IsADirectoryError(
            f"Destination path '{dest_path}' is a directory, not an executable file. "
            "Pass a file path (for example '<dir>/emu-dev-cli') to --path."
        )
    dest_dir = os.path.dirname(dest_path)
    if dest_dir:
        fs_ops["ensure_managed_dir"](dest_dir, ufs)
    if symlink_already_targets(dest_path, release_bin):
        return
    if release_copy.is_same_file_target(release_bin, dest_path):  # type: ignore[attr-defined]
        return
    managed = bool(fs_ops["is_managed_path"](dest_path, ufs))
    if not managed and (os.path.exists(dest_path) or os.path.islink(dest_path)):
        release_copy.safe_unlink(dest_path)  # type: ignore[attr-defined]
        if os.path.exists(dest_path) or os.path.islink(dest_path):
            parent_dir = dest_dir or os.path.dirname(os.path.abspath(dest_path))
            raise PermissionError(
                f"Could not replace existing launcher at '{dest_path}'. "
                f"Close running 'emu-dev-cli' instances or verify write permissions on '{parent_dir}'."
            )
    try:
        if managed:
            fs_ops["safe_symlink"](release_bin, dest_path, ufs)
        else:
            symlink_fn(release_bin, dest_path)
    except OSError as exc:
        is_unsupported = (
            exc.errno == errno.EPERM
            or getattr(exc, "winerror", None) == _WIN_ERROR_PRIVILEGE_NOT_HELD
        )
        if isinstance(exc, PermissionError) and not is_unsupported:
            raise
        LOGGER.debug(
            "Symlink %s -> %s failed (%s); copying executable",
            dest_path,
            release_bin,
            exc,
        )
        is_windows = platform.system().lower() == "windows"
        if managed:
            fs_ops["safe_copy_file"](
                release_bin, dest_path, ufs, mode=None if is_windows else 0o755
            )
        else:
            release_copy.copy_executable(release_bin, dest_path)  # type: ignore[attr-defined]


def build_sudo_link_shell_cmd(
    release_bin: str, dest_path: str, release_copy: object
) -> str | bool:
    """Returns shell command for sudo linking, True if already linked, or False if invalid."""
    if is_directory_destination(dest_path):
        return False
    if symlink_already_targets(dest_path, release_bin):
        return True
    if release_copy.is_same_file_target(release_bin, dest_path):  # type: ignore[attr-defined]
        return True
    dest_dir = os.path.dirname(dest_path)
    q_bin, q_dest = shlex.quote(release_bin), shlex.quote(dest_path)
    link_cmd = (
        f"([ ! -d {q_dest} ] || [ -L {q_dest} ]) && ("
        f"ln -sfn {q_bin} {q_dest} || (rm -f {q_dest} && cp {q_bin} {q_dest}))"
    )
    return (
        f"mkdir -p {shlex.quote(dest_dir)} && ({link_cmd})" if dest_dir else link_cmd
    )


__all__ = [
    "build_sudo_link_shell_cmd",
    "is_directory_destination",
    "is_same_dir_target",
    "link_launcher_destination",
    "should_refresh_plugin",
    "stage_auxiliary_tools",
    "stage_release_tree",
    "symlink_already_targets",
]
