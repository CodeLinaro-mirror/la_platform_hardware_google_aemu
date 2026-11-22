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
"""Pure zero-I/O commit-diff formal spec hygiene and manifest screening."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Final, NamedTuple, TypeVar

from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
)
from lib.formal.anchor_primitives import require_nonempty_str
from lib.formal.anchors import FormalGateError, normalize_relative_path
from lib.formal.manifest_monotonic import (
    FORMAL_SPEC_EXTENSIONS,
    FORMAL_SPEC_FILENAMES,
    VERIFICATION_MANIFEST_PATH,
    manifest_registered_paths,
    merge_monotonic_manifests,
    normalize_manifest_path,
    parse_manifest_json,
)

__PURE_ZERO_IO__: Final[bool] = True

_T = TypeVar("_T")

_ALLOWED_REGULAR_MODES: Final[frozenset[str]] = frozenset(
    {"", "100644", "100755"})
_MANIFEST_FALLBACK_PATHS: Final[tuple[str, ...]] = (
    VERIFICATION_MANIFEST_PATH,
    f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
    f"hardware/google/aemu/{VERIFICATION_MANIFEST_PATH}",
    f"hardware/google/aemu/tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
)


@dataclass(frozen=True)
class FormalSpecHygieneResult:
    """Structured outcome from `check_formal_spec_hygiene`."""

    ok: bool
    violations: tuple[str, ...] = ()
    stray_spec_paths: tuple[str, ...] = ()
    merged_manifest: Mapping[str, Any] | None = None


def _is_formal_spec_path(norm_path: str) -> bool:
    posix = PurePosixPath(norm_path)
    return (posix.name.lower() in FORMAL_SPEC_FILENAMES
            or posix.suffix.lower() in FORMAL_SPEC_EXTENSIONS)


def _read_manifest_blob(
    provider: CommitFileProvider,
    sha: str,
    candidates: Sequence[str],
) -> tuple[str | None, str, str | None]:
    found: list[tuple[str, str]] = []
    for cand in candidates:
        text = provider.read_blob_text(sha, cand, encoding_errors="strict")
        if text is not None:
            found.append((cand, text))
    if len(found) > 1:
        paths = [cand for cand, _ in found]
        raise FormalGateError(
            f"Multiple verification manifests coexist in {sha!r}: {paths}.")
    if not found:
        return None, "", None
    cand, text = found[0]
    prefix = (cand[:-len(VERIFICATION_MANIFEST_PATH)]
              if cand.endswith(VERIFICATION_MANIFEST_PATH) else "")
    return text, prefix, cand


class _ScannedFormalDiffs(NamedTuple):
    formal_entries: list[tuple[TreeDiffEntry, str, str, bool]]
    manifest_cands: list[str]
    manifest_mode_violations: list[str]


def _scan_formal_diffs(diffs: Sequence[TreeDiffEntry]) -> _ScannedFormalDiffs:
    """Extracts `(entry, raw_rel, norm_spec, is_removed)` and manifests."""
    formal_entries: list[tuple[TreeDiffEntry, str, str, bool]] = []
    manifest_cands: list[str] = []
    manifest_mode_violations: list[str] = []
    for entry in diffs:
        raw_new = (normalize_relative_path(entry.new_path, label="new_path") if
                   entry.new_path and entry.new_path != "/dev/null" else None)
        raw_old = (normalize_relative_path(entry.old_path, label="old_path") if
                   entry.old_path and entry.old_path != "/dev/null" else None)
        norm_new = normalize_manifest_path(
            raw_new) if raw_new is not None else None
        norm_old = normalize_manifest_path(
            raw_old) if raw_old is not None else None
        for raw_p, norm_p in ((raw_new, norm_new), (raw_old, norm_old)):
            if (raw_p is not None and norm_p == VERIFICATION_MANIFEST_PATH
                    and raw_p not in manifest_cands):
                manifest_cands.append(raw_p)
        if (raw_new is not None and norm_new == VERIFICATION_MANIFEST_PATH
                and entry.new_mode not in _ALLOWED_REGULAR_MODES):
            manifest_mode_violations.append(
                f"Non-regular file mode {entry.new_mode!r} forbidden for "
                f"verification manifest {raw_new!r}.")
        if (raw_new is not None and norm_new is not None
                and _is_formal_spec_path(raw_new)):
            formal_entries.append((entry, raw_new, norm_new, False))
        if (raw_old is not None and norm_old is not None
                and _is_formal_spec_path(raw_old) and raw_old != raw_new):
            formal_entries.append((entry, raw_old, norm_old, True))
    return _ScannedFormalDiffs(
        formal_entries=formal_entries,
        manifest_cands=manifest_cands,
        manifest_mode_violations=manifest_mode_violations,
    )


def _capture_gate_call(
    fn: Callable[[], _T],
    violations: list[str],
) -> tuple[_T | None, bool]:
    try:
        return fn(), True
    except (CommitFileProviderError, FormalGateError, ValueError) as exc:
        violations.append(getattr(exc, "message", str(exc)))
        return None, False


class _MergedManifestResult(NamedTuple):
    commit_obj: Mapping[str, Any] | None
    tip_prefix: str
    registered_paths: set[str]
    merged_manifest: Mapping[str, Any] | None
    violations: list[str]


def _load_and_merge_manifests(
    provider: CommitFileProvider,
    base: str,
    tip: str,
    manifest_cands: Sequence[str],
    manifest_mode_violations: Sequence[str],
) -> _MergedManifestResult:
    violations: list[str] = list(manifest_mode_violations)
    base_res, base_read_ok = _capture_gate_call(
        lambda: _read_manifest_blob(provider, base, manifest_cands),
        violations,
    )
    base_txt, _, base_path = base_res if base_res is not None else (None, "",
                                                                    None)
    tip_res, tip_read_ok = ((
        None, False) if manifest_mode_violations else _capture_gate_call(
            lambda: _read_manifest_blob(provider, tip, manifest_cands),
            violations,
        ))
    tip_txt, tip_pref, tip_path = (tip_res if tip_res is not None else
                                   (None, "", None))
    moved = (base_path is not None and tip_path is not None
             and base_path != tip_path)
    if moved:
        violations.append(
            f"Verification manifest cannot move from {base_path!r} to "
            f"{tip_path!r}.")
    base_obj, base_parse_ok = _capture_gate_call(
        lambda: parse_manifest_json(base_txt, "base"),
        violations,
    )
    commit_obj, tip_parse_ok = _capture_gate_call(
        lambda: parse_manifest_json(tip_txt, "commit"),
        violations,
    )
    base_ok = base_read_ok and base_parse_ok
    tip_ok = (not manifest_mode_violations and not moved and tip_read_ok
              and tip_parse_ok)
    reg_paths: set[str] = set()
    schema_ok = tip_ok
    if commit_obj is not None:
        parsed_paths, schema_ok = _capture_gate_call(
            lambda: manifest_registered_paths(commit_obj),
            violations,
        )
        if parsed_paths is not None:
            reg_paths = parsed_paths
    merged: Mapping[str, Any] | None = None
    if base_ok and tip_ok and schema_ok and (base_obj is not None
                                             or commit_obj is not None):
        merged, _ = _capture_gate_call(
            lambda: merge_monotonic_manifests(base_obj, commit_obj),
            violations,
        )
    return _MergedManifestResult(
        commit_obj=commit_obj,
        tip_prefix=tip_pref,
        registered_paths=reg_paths,
        merged_manifest=merged,
        violations=violations,
    )


def _screen_formal_entries(
    provider: CommitFileProvider,
    tip: str,
    tip_pref: str,
    formal_entries: Sequence[tuple[TreeDiffEntry, str, str, bool]],
    commit_obj: Mapping[str, Any] | None,
    reg_paths: set[str],
    violations: list[str],
) -> list[str]:
    stray: list[str] = []
    expected_reg_paths = {
        normalize_relative_path(f"{tip_pref}{reg}")
        for reg in reg_paths
    }
    for entry, raw_path, norm_spec, is_removed in formal_entries:
        if is_removed or entry.new_path is None:
            if raw_path in expected_reg_paths:
                violations.append(
                    f"Registered formal spec {raw_path!r} cannot be deleted.")
            continue
        is_registered = (commit_obj is not None and norm_spec in reg_paths
                         and raw_path in expected_reg_paths)
        if entry.new_mode not in _ALLOWED_REGULAR_MODES:
            violations.append(
                f"Non-regular file mode {entry.new_mode!r} forbidden for "
                f"formal spec {raw_path!r}.")
            if not is_registered:
                stray.append(raw_path)
            continue
        new_path = entry.new_path
        blob, blob_ok = _capture_gate_call(
            lambda p=new_path: provider.read_blob_text(
                tip, p, encoding_errors="strict"),
            violations,
        )
        if not blob_ok:
            if not is_registered:
                stray.append(raw_path)
            continue
        if blob is None or not blob.strip():
            violations.append(f"Empty or 0-byte formal spec {raw_path!r}.")
            stray.append(raw_path)
        elif commit_obj is None:
            violations.append(f"Stray formal spec {raw_path!r} committed "
                              f"without {VERIFICATION_MANIFEST_PATH}.")
            stray.append(raw_path)
        elif not is_registered:
            violations.append(
                f"Unregistered formal spec {raw_path!r} absent from "
                f"{VERIFICATION_MANIFEST_PATH}.")
            stray.append(raw_path)
    for reg in sorted(reg_paths):
        reg_full = normalize_relative_path(f"{tip_pref}{reg}")
        blob, blob_ok = _capture_gate_call(
            lambda p=reg_full: provider.read_blob_text(
                tip, p, encoding_errors="strict"),
            violations,
        )
        if blob_ok and (blob is None or not blob.strip()):
            violations.append(
                f"Registered formal spec {reg!r} missing or empty in {tip!r}.")
    return stray


def check_formal_spec_hygiene(
    commit_file_provider: CommitFileProvider,
    base_sha: str,
    commit_sha: str,
    *,
    raise_on_error: bool = False,
) -> FormalSpecHygieneResult:
    """Screens stray/0-byte formal specs and enforces monotonic manifests."""
    base = require_nonempty_str(base_sha, label="base_sha")
    tip = require_nonempty_str(commit_sha, label="commit_sha")
    scanned = _scan_formal_diffs(commit_file_provider.diff_trees(base, tip))
    if not scanned.formal_entries and not scanned.manifest_cands:
        return FormalSpecHygieneResult(ok=True)
    manifest_cands = list(scanned.manifest_cands)
    for fallback in _MANIFEST_FALLBACK_PATHS:
        if fallback not in manifest_cands:
            manifest_cands.append(fallback)
    manifest_state = _load_and_merge_manifests(
        commit_file_provider,
        base,
        tip,
        manifest_cands,
        scanned.manifest_mode_violations,
    )
    stray = _screen_formal_entries(
        commit_file_provider,
        tip,
        manifest_state.tip_prefix,
        scanned.formal_entries,
        manifest_state.commit_obj,
        manifest_state.registered_paths,
        manifest_state.violations,
    )
    if raise_on_error and manifest_state.violations:
        raise FormalGateError(
            "; ".join(manifest_state.violations),
            error_code="FORMAL_SPEC_HYGIENE_ERROR",
        )
    return FormalSpecHygieneResult(
        ok=not manifest_state.violations,
        violations=tuple(manifest_state.violations),
        stray_spec_paths=tuple(sorted(set(stray))),
        merged_manifest=manifest_state.merged_manifest,
    )


__all__ = [
    "FORMAL_SPEC_EXTENSIONS",
    "FORMAL_SPEC_FILENAMES",
    "FormalSpecHygieneResult",
    "VERIFICATION_MANIFEST_PATH",
    "check_formal_spec_hygiene",
    "merge_monotonic_manifests",
    "normalize_manifest_path",
]
