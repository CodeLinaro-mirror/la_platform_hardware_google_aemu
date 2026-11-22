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
"""Shared Layer-2 input normalization and formatting helpers for dialects."""

from __future__ import annotations

import os
from pathlib import Path

from lib.commit_dialects import (
    CommitDialect,
    DEFAULT_COMMIT_DIALECT,
    DIALECT_SPECS,
    DialectSpec,
    coerce_commit_dialect,
    resolve_commit_dialect,
)


def optional_nonblank_str(value: object) -> str | None:
    """Returns trimmed text if `value` is a non-blank `str`, else `None`."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def normalize_optional_dialect(dialect: object) -> object:
    """Returns `None` for unset or blank-string dialects; preserves bad types.

    Preserves `CommitDialect` (`str` enum subclass) without downgrading to
    plain `str`. Non-string invalid types (such as `int`) are returned verbatim
    so callers fail closed with `TypeError` instead of silently falling back.
    """
    if isinstance(dialect, str) and not isinstance(dialect, CommitDialect):
        cleaned = dialect.strip()
        return cleaned or None
    return dialect


def optional_repo_path(value: object) -> Path | str | None:
    """Returns `value` (preserving literal path whitespace) if non-blank, else `None`."""
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
        if isinstance(raw, str) and raw.strip():
            return Path(raw)
    return None


def expand_repo_path(
    raw: os.PathLike[str] | str,
    *,
    resolve: bool = False,
    label: str = "repository path",
) -> Path:
    """Expands `~` (and optionally resolves) `raw`, preserving path whitespace.

    Literal leading and trailing whitespace on non-blank `str` and
    `os.PathLike` values is preserved so POSIX directory names containing
    whitespace round-trip identically.

    Raises:
        TypeError: If `raw` is not `str` or a `str`-valued `os.PathLike`.
        ValueError: If `raw` is empty/whitespace-only, contains a NUL byte,
            cannot expand `~` (e.g. `~unknownuser`), or fails `Path.resolve()`.
    """
    raw_text = os.fspath(raw)
    if not isinstance(raw_text, str):
        raise TypeError(
            f"Expected str or str-valued PathLike for {label}; "
            f"got {type(raw).__name__}."
        )
    if not raw_text or not raw_text.strip():
        raise ValueError(f"Invalid {label} {raw_text!r}: path is empty.")
    if "\x00" in raw_text:
        raise ValueError(
            f"Invalid {label} {raw_text!r}: embedded null byte in path."
        )
    try:
        expanded = Path(raw_text).expanduser()
        return expanded.resolve() if resolve else expanded
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Invalid {label} {raw_text!r}: {exc}") from exc


def resolve_dialect_input(
    dialect: object = None,
    *,
    repo_root: object = None,
    project_name: object = None,
    rel_path: object = None,
    path_label: str = "repository path",
) -> tuple[DialectSpec, str]:
    """Resolves `(DialectSpec, source)` in precedence order.

    Precedence:
    1. Non-blank `dialect` (`source="explicit_dialect"`).
    2. Non-blank `project_name` matching a rule (`source="explicit_project"`).
    3. Non-blank `rel_path` matching a rule (`source="explicit_rel_path"`).
    4. Non-blank `repo_root` expanded and resolved via `expand_repo_path`
       (`source` from `lib.commit_dialects.resolve_commit_dialect`).
    5. Default fallback `DIALECT_SPECS[DEFAULT_COMMIT_DIALECT]`
       (`source="default"`).

    Blank/whitespace strings are treated as unset, and non-string optional
    values for `project_name`/`rel_path` or unsupported `repo_root` values are
    ignored safely. Short-circuits before expanding, resolving, or validating
    `repo_root` whenever `dialect`, `project_name`, or `rel_path` matches an
    earlier rule.

    Raises:
        TypeError: If `dialect` is a non-`None` unsupported type (e.g. `int`).
        ValueError: If `dialect` is an unknown dialect string, or if
            `repo_root` cannot be expanded or resolved (`~unknownuser`, NUL).
    """
    norm_dialect = normalize_optional_dialect(dialect)
    if norm_dialect is not None:
        if isinstance(norm_dialect, (CommitDialect, DialectSpec, str)):
            return coerce_commit_dialect(norm_dialect), "explicit_dialect"
        raise TypeError(
            "Expected CommitDialect, DialectSpec, str, or None; got "
            f"{type(norm_dialect).__name__}."
        )
    proj = optional_nonblank_str(project_name)
    rel = optional_nonblank_str(rel_path)
    if proj is not None or rel is not None:
        early = resolve_commit_dialect(None, project_name=proj, rel_path=rel)
        if early.source != "default":
            return early.spec, early.source
    raw_repo = optional_repo_path(repo_root)
    if raw_repo is not None:
        repo = expand_repo_path(raw_repo, resolve=True, label=path_label)
        res = resolve_commit_dialect(repo, project_name=proj, rel_path=rel)
        return res.spec, res.source
    return DIALECT_SPECS[DEFAULT_COMMIT_DIALECT], "default"


def format_dialect_names(*, backticks: bool = False) -> str:
    """Formats supported `CommitDialect` identifiers for docs/help/schemas."""
    if backticks:
        return ", ".join(f"`{member.value}`" for member in CommitDialect)
    return ", ".join(member.value for member in CommitDialect)


__all__ = [
    "expand_repo_path",
    "format_dialect_names",
    "normalize_optional_dialect",
    "optional_nonblank_str",
    "optional_repo_path",
    "resolve_dialect_input",
]
