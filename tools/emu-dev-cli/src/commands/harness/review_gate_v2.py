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

"""Gate v2 enhancements for Review Swarm: Stage 0 checks, context hydration, and Stage 2 verifier.

Implements the 3-stage architecture validated on the 13-week Gerrit review benchmark:
  - Stage 0 (`run_deterministic_stage0`): zero-token deterministic checks for commit tags,
    `cc_binary_with_manifest`, `BUILD.bazel` syntax/missing inputs, raw `std::fstream`,
    missing `goldfish/...` headers, and undeclared `goldfish_*` C symbols.
  - Stage 1 Context Hydration (`build_enclosing_file_context`) and Severity Normalization
    (`normalize_stage1_outputs`): provides fair per-file enclosing source windows and paired
    headers so specialists do not hallucinate missing guards, and caps style/hygiene categories
    at `warning`/`nit`.
  - Stage 2 Refutation Verifier (`build_refutation_verifier_prompt`, `apply_verifier_decisions`):
    verifies candidate `blocking` findings against enclosing source context before they can block
    a Gerrit upload.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any, Final

from commands.harness.review_targets import parse_unified_diff_hunk_entries
from lib.commit_dialect_inputs import (
    expand_repo_path,
    first_repo_path,
    normalize_optional_dialect,
    optional_nonblank_str,
    resolve_dialect_input,
    select_target_repo_path,
)
from lib.commit_dialects import (
    CommitDialect,
    DEFAULT_COMMIT_DIALECT,
    DialectSpec,
    audit_commit_message,
)
from lib.commit_file_provider import CommitFileProvider
from lib.formal.stage0_tree_checks import (
    append_companion_headers,
    check_bazel_file_stage0,
    check_cpp_file_stage0,
    read_repo_file_text,
    require_commit_sha,
)
from lib.formal.stage0_tree_checks_candidates import (
    DEFAULT_MAX_VERIFIER_CANDIDATES,
    IndexedBlockingCandidate as IndexedBlockingCandidate,
    apply_decisions_to_findings,
    apply_decisions_to_specialist_outputs,
    build_verifier_candidate_payload,
    index_blocking_candidates as index_blocking_candidates,
    index_specialist_output_candidates as index_specialist_output_candidates,
)

CONTEXT_WINDOW_RADIUS: int = 45
MAX_ENCLOSING_CHARS_PER_FILE: int = 12000
MAX_ENCLOSING_TOTAL_CHARS: int = 48000
MAX_VERIFIER_CANDIDATES: int = DEFAULT_MAX_VERIFIER_CANDIDATES
NEAR_HUNK_SNAP_DISTANCE: int = 8
LITE_SWARM_MAX_CODE_LINES: int = 30

CODE_REVIEW_EXTENSIONS: frozenset[str] = frozenset({
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hh",
    ".hpp",
    ".hxx",
    ".py",
    ".kt",
    ".kts",
    ".java",
    ".rs",
    ".go",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".sh",
    ".bash",
    ".mm",
    ".m",
    ".proto",
})

BLOCKING_CAPABLE_SPECIALISTS: frozenset[str] = frozenset({
    "stage0-deterministic",
    "concurrency-and-safety-auditor",
    "unicode-and-platform-auditor",
    "control-flow-auditor",
})

BLOCKING_CAPABLE_CATEGORIES: frozenset[str] = frozenset({
    "concurrency",
    "unicode",
    "logic",
    "contracts",
    "build",
})

SEVERITY_RANK: dict[str, int] = {
    "blocking": 0,
    "warning": 1,
    "nit": 2,
}

VERIFIER_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "decisions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "candidate_index": {"type": "INTEGER"},
                    "action": {
                        "type": "STRING",
                        "enum": ["keep_blocking", "downgrade_warning", "drop"],
                    },
                    "reason": {"type": "STRING"},
                },
                "required": ["candidate_index", "action", "reason"],
            },
        },
    },
    "required": ["decisions"],
}

_STAGE0_BLOCKING_COMMIT_CODES: Final[frozenset[str]] = frozenset({
    "FORBIDDEN_TRAILER",
    "FORBIDDEN_COLON_TRAILER",
    "BANNED_CODENAME",
})


def resolve_manifest_commit_dialect(
    target_manifest: Mapping[str, Any],
    repo_dir: str | Path = ".",
) -> DialectSpec:
    """Resolves the target's `DialectSpec` from manifest metadata and repo path.

    Precedence: explicit `commit_dialect` or `dialect` (blank strings are
    ignored), `project_name` (or `project` unless bare local `git_commit` folder
    basename), `rel_path`, `repo_dir` (remote `gerrit_cl` targets ignore
    relative current-dir `repo_dir` fallbacks to avoid leaking shell CWD), then
    `DEFAULT_COMMIT_DIALECT`.

    Raises:
        TypeError: If an explicit `commit_dialect`/`dialect` has an invalid type.
        ValueError: If an explicit dialect string is unknown, or if a consulted
            repository path cannot be expanded or resolved.
    """
    explicit_dialect = next(
        (
            norm
            for key in ("commit_dialect", "dialect")
            if (norm := normalize_optional_dialect(target_manifest.get(key)))
            is not None
        ),
        None,
    )
    project_name = optional_nonblank_str(target_manifest.get("project_name"))
    if project_name is None:
        raw_proj = optional_nonblank_str(target_manifest.get("project"))
        # `fetch_git_commit_target` stores bare folder basename in `project`.
        if raw_proj is not None and (
            target_manifest.get("target_type") != "git_commit" or "/" in raw_proj
        ):
            project_name = raw_proj

    # Never leak the caller's shell CWD onto remote `gerrit_cl` manifests
    # when no explicit repository directory was provided.
    repo_root = select_target_repo_path(
        target_manifest.get("repo_dir"),
        repo_dir,
        isolate_cwd=(target_manifest.get("target_type") == "gerrit_cl"),
    )

    spec, _ = resolve_dialect_input(
        explicit_dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=target_manifest.get("rel_path"),
    )
    return spec


def _resolve_manifest_repo_root(
    target_manifest: Mapping[str, Any],
    repo_dir: str | Path = ".",
) -> Path:
    """Resolves effective local repo root (`manifest.repo_dir`, `repo_dir`, or `.`)."""
    cand = first_repo_path(target_manifest.get("repo_dir"), repo_dir) or "."
    return expand_repo_path(cand, resolve=True)


def _resolve_provider_commit_sha(
    target_manifest: Mapping[str, Any],
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
) -> str | None:
    """Resolves `commit_sha` for `CommitFileProvider` calls; `None` on disk."""
    if commit_file_provider is None:
        return require_commit_sha(None, commit_sha)
    raw_sha = (
        commit_sha
        if commit_sha is not None
        else (
            target_manifest.get("commit_sha")
            or target_manifest.get("current_revision")
        )
    )
    return require_commit_sha(commit_file_provider, raw_sha)


def _check_commit_message_stage0(
    commit_message: str,
    *,
    dialect: CommitDialect | DialectSpec | str = DEFAULT_COMMIT_DIALECT,
) -> list[dict[str, Any]]:
    """Checks `commit_message` via `lib.commit_dialects`.

    Blank/whitespace string `dialect` values fall back to `DEFAULT_COMMIT_DIALECT`.
    """
    if not commit_message.strip():
        return []
    spec, _ = resolve_dialect_input(dialect)
    result = audit_commit_message(
        commit_message,
        dialect=spec,
        check_imperative=False,
    )
    return [
        {
            "file": "COMMIT_MSG",
            "line": issue.line or 1,
            "severity": (
                "blocking"
                if issue.code in _STAGE0_BLOCKING_COMMIT_CODES
                else "warning"
            ),
            "category": "commit",
            "code": issue.code,
            "message": issue.message,
            "suggested_fix": issue.remediation,
        }
        for issue in result.issues
    ]


def _extract_diff_text(target_manifest: dict[str, Any]) -> str:
    """Returns the unified diff string from `target_manifest` (`diff_text` or `unified_diff`)."""
    return str(target_manifest.get("diff_text") or target_manifest.get("unified_diff") or "")


def run_deterministic_stage0(
    target_manifest: dict[str, Any],
    repo_dir: str | Path = ".",
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> list[dict[str, Any]]:
    """Runs fast, zero-token deterministic checks on the diff and commit message."""
    effective_sha = _resolve_provider_commit_sha(
        target_manifest, commit_file_provider, commit_sha
    )
    repo_root = _resolve_manifest_repo_root(target_manifest, repo_dir)
    commit_msg = str(target_manifest.get("commit_message") or "")
    commit_spec = resolve_manifest_commit_dialect(target_manifest, repo_dir=repo_dir)
    diff_text = _extract_diff_text(target_manifest)
    hunk_entries = parse_unified_diff_hunk_entries(diff_text)

    findings = _check_commit_message_stage0(commit_msg, dialect=commit_spec)
    for file_path, entries in hunk_entries.items():
        if file_path.endswith(("BUILD.bazel", "BUILD")):
            findings.extend(
                check_bazel_file_stage0(
                    file_path,
                    entries,
                    repo_root,
                    commit_file_provider=commit_file_provider,
                    commit_sha=effective_sha,
                )
            )
        if file_path.endswith((".cc", ".cpp", ".h", ".hpp", ".c")):
            findings.extend(
                check_cpp_file_stage0(
                    file_path,
                    entries,
                    repo_root,
                    commit_file_provider=commit_file_provider,
                    commit_sha=effective_sha,
                )
            )

    return [
        {
            "specialist": "stage0-deterministic",
            "role": "Stage 0 Deterministic Gate",
            "model": "deterministic",
            "checked_count": len(hunk_entries) + (1 if commit_msg.strip() else 0),
            "duplicate_count": 0,
            "finding_count": len(findings),
            "findings": findings,
            "duration_sec": 0.01,
        }
    ]


def _merge_line_windows(
    modified_lines: list[int],
    total_lines: int,
    radius: int = CONTEXT_WINDOW_RADIUS,
) -> list[tuple[int, int]]:
    """Merges `[ln - radius, ln + radius]` intervals around `modified_lines`."""
    windows: list[tuple[int, int]] = []
    for ln in modified_lines:
        start = max(1, ln - radius)
        end = min(total_lines, ln + radius)
        if windows and start <= windows[-1][1] + 5:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))
    return windows


def build_enclosing_file_context(
    target_manifest: dict[str, Any],
    repo_dir: str | Path = ".",
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> str:
    """Extracts line-numbered enclosing context around modified hunks for each changed file."""
    effective_sha = _resolve_provider_commit_sha(
        target_manifest, commit_file_provider, commit_sha
    )
    repo_root = _resolve_manifest_repo_root(target_manifest, repo_dir)
    diff_text = _extract_diff_text(target_manifest)
    hunk_entries = parse_unified_diff_hunk_entries(diff_text)
    if not hunk_entries:
        return "(no changed files)"

    sections: list[str] = []
    total_chars = 0
    num_files = max(1, len(hunk_entries))
    per_file_budget = min(
        MAX_ENCLOSING_CHARS_PER_FILE,
        max(3000, MAX_ENCLOSING_TOTAL_CHARS // num_files),
    )

    for file_path, entries in hunk_entries.items():
        if total_chars >= MAX_ENCLOSING_TOTAL_CHARS:
            break
        loaded = read_repo_file_text(
            repo_root,
            file_path,
            commit_file_provider=commit_file_provider,
            commit_sha=effective_sha,
        )
        if loaded is None:
            continue
        resolved_rel, content = loaded
        file_lines = content.splitlines()
        if not file_lines:
            continue

        mod_lines = sorted({ln for ln, _ in entries if 1 <= ln <= len(file_lines)})
        if not mod_lines:
            continue
        mod_set = set(mod_lines)
        windows = _merge_line_windows(mod_lines, len(file_lines))

        file_snippets: list[str] = []
        file_chars = 0
        for start, end in windows:
            numbered = [
                f"{'+' if ln in mod_set else ' '} {ln:4d}: {file_lines[ln - 1]}"
                for ln in range(start, end + 1)
            ]
            block = f"--- {file_path} (lines {start}..{end} of {len(file_lines)}) ---\n" + "\n".join(numbered)
            if file_chars + len(block) > per_file_budget and file_snippets:
                break
            file_snippets.append(block)
            file_chars += len(block)

        if file_snippets:
            section_text = f"### Enclosing File Context: `{file_path}`\n" + "\n\n".join(file_snippets)
            sections.append(section_text)
            total_chars += len(section_text)
            append_companion_headers(
                file_path,
                None,
                file_lines,
                sections,
                repo_root=repo_root,
                resolved_rel_path=resolved_rel,
                commit_file_provider=commit_file_provider,
                commit_sha=effective_sha,
            )

    return "\n\n".join(sections) if sections else "(enclosing file context unavailable)"


def normalize_stage1_outputs(
    raw_results: list[dict[str, Any]],
    changed_lines_by_file: dict[str, set[int]],
) -> list[dict[str, Any]]:
    """Normalizes Stage 1 findings: caps advisory categories at `warning` and snaps near-hunk lines."""
    normalized_results: list[dict[str, Any]] = []
    for res in raw_results:
        spec_name = str(res.get("specialist") or "")
        spec_can_block = spec_name in BLOCKING_CAPABLE_SPECIALISTS
        cleaned_findings: list[dict[str, Any]] = []
        for raw_f in res.get("findings") or []:
            if not isinstance(raw_f, dict):
                continue
            f = dict(raw_f)
            sev = str(f.get("severity") or "warning").lower().strip()
            cat = str(f.get("category") or "complexity").lower().strip()
            if sev == "blocking" and not (
                spec_name == "stage0-deterministic"
                or (spec_can_block and cat in BLOCKING_CAPABLE_CATEGORIES)
            ):
                sev = "warning"
            f["severity"] = sev
            f["category"] = cat

            fpath = str(f.get("file") or "").strip()
            line_num = int(f.get("line") or 0)
            valid_lines = changed_lines_by_file.get(fpath, set())
            if fpath != "COMMIT_MSG" and valid_lines and line_num not in valid_lines:
                nearest = min(valid_lines, key=lambda valid_ln: abs(valid_ln - line_num))
                if abs(nearest - line_num) <= NEAR_HUNK_SNAP_DISTANCE:
                    f["line"] = nearest

            cleaned_findings.append(f)

        cleaned_findings.sort(
            key=lambda item: SEVERITY_RANK.get(str(item.get("severity", "nit")), 3)
        )
        normalized_results.append({
            **res,
            "findings": cleaned_findings,
        })
    return normalized_results


def collect_blocking_candidates(
    stage1_findings: list[dict[str, Any]],
    *,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
) -> list[dict[str, Any]]:
    """Returns up to `max_candidates` un-reordered LLM `blocking` findings.

    For priority-reordered Stage 2 verification, call
    `index_blocking_candidates(..., priority_key=...)` directly so each record
    retains its `origin_ordinal` into `apply_verifier_decisions(..., indexed_candidates=...)`.
    """
    indexed = index_blocking_candidates(
        stage1_findings,
        max_candidates=max_candidates,
    )
    return [dict(rec.finding) for rec in indexed]


def build_refutation_verifier_prompt(
    target_manifest: dict[str, Any],
    blocking_candidates: Sequence[Mapping[str, Any] | IndexedBlockingCandidate],
    enclosing_context: str,
) -> str:
    """Builds the Stage 2 Refutation Verifier prompt to audit candidate `blocking` findings."""
    candidates_json = json.dumps(
        build_verifier_candidate_payload(blocking_candidates),
        indent=2,
        ensure_ascii=False,
    )
    diff_text = _extract_diff_text(target_manifest)
    if len(diff_text) > 45000:
        diff_text = diff_text[:45000] + "\n... [diff truncated] ..."

    return (
        "You are the **Stage 2 Refutation Verifier** for the Android Emulator Pre-Upload Review Gate.\n"
        "Your job is to protect engineers from false-positive blocking reviews while ensuring genuine "
        "severe defects remain `keep_blocking`.\n\n"
        "### Verification Rules\n"
        "For EVERY candidate blocking finding below, inspect the Enclosing File Context and Unified Diff:\n"
        "1. **`keep_blocking`**: Choose this when the finding identifies a plausible or definite runtime bug, "
        "race condition, deadlock, memory/lifetime/handle leak, missing null/bounds/status check, API or "
        "state-machine bug, cross-platform/Unicode bug, or build breakage in the changed code — unless "
        "you can point to an explicit line in the Enclosing File Context that ALREADY handles or prevents it.\n"
        "2. **`downgrade_warning`**: Choose this when the finding is a valid improvement, design/architecture "
        "concern, error-message improvement, or edge-case hardening, OR when you are uncertain whether it is "
        "a hard runtime bug. NEVER use `drop` for plausible code issues — prefer `downgrade_warning` so "
        "useful engineering feedback is preserved without blocking upload!\n"
        "3. **`drop`**: Choose this ONLY when you can prove from the Enclosing File Context or Diff that the "
        "finding is factually false (e.g., the lock/check/include it claims is missing is explicitly present "
        "in the file, or it contradicts the code on that line).\n\n"
        f"### Candidate Blocking Findings\n```json\n{candidates_json}\n```\n\n"
        f"### Enclosing File Context\n```text\n{enclosing_context}\n```\n\n"
        f"### Unified Diff\n```diff\n{diff_text}\n```\n"
    )


def apply_verifier_decisions(
    stage0_findings: list[dict[str, Any]],
    stage1_findings: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
) -> list[dict[str, Any]]:
    """Applies Stage 2 Verifier decisions keyed by `origin_ordinal`.

    Overflow candidates beyond `max_candidates` (or absent from
    `indexed_candidates`) remain `"keep_blocking"`.
    """
    return apply_decisions_to_findings(
        stage0_findings,
        stage1_findings,
        verifier_result,
        indexed_candidates=indexed_candidates,
        max_candidates=max_candidates,
    )


def apply_verifier_to_specialist_outputs(
    specialist_outputs: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
) -> list[dict[str, Any]]:
    """Applies Stage 2 Verifier decisions keyed by `origin_ordinal` to outputs.

    Overflow candidates beyond `max_candidates` (or absent from
    `indexed_candidates`) remain `"keep_blocking"`.
    """
    return apply_decisions_to_specialist_outputs(
        specialist_outputs,
        verifier_result,
        indexed_candidates=indexed_candidates,
        max_candidates=max_candidates,
    )


def classify_review_risk_tier(
    target_manifest: dict[str, Any],
    repo_dir: str | Path = ".",
    force_full: bool = False,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Classifies a change into `stage0_blocked`, `stage0_only`, `lite`, or `full` risk tiers.

    - `stage0_blocked`: Stage 0 deterministic checks found >=1 `blocking` defect (0 LLM tokens).
    - `stage0_only`: 0 code lines changed (docs, configs, OWNERS, or BUILD.bazel passing Stage 0),
      or `code_lines_changed <= AEMU_STAGE0_ONLY_MAX_CODE_LINES` (0 LLM tokens).
    - `lite`: 1..`LITE_SWARM_MAX_CODE_LINES` (30) modified code lines; runs fast `flash` wave.
    - `full`: >`LITE_SWARM_MAX_CODE_LINES` modified code lines or `force_full=True`.
    """
    stage0_outputs = run_deterministic_stage0(
        target_manifest,
        repo_dir=repo_dir,
        commit_file_provider=commit_file_provider,
        commit_sha=commit_sha,
    )
    stage0_findings = stage0_outputs[0].get("findings") or []
    stage0_blocking = sum(1 for f in stage0_findings if f.get("severity") == "blocking")

    changed_map = target_manifest.get("changed_lines_by_file") or {}
    code_files: list[str] = []
    code_lines_changed = 0
    for fpath, lines in changed_map.items():
        ext = PurePosixPath(str(fpath)).suffix.lower()
        if ext in CODE_REVIEW_EXTENSIONS:
            code_files.append(str(fpath))
            code_lines_changed += len(lines or [])

    try:
        stage0_max_code_lines = max(
            0, int(os.environ.get("AEMU_STAGE0_ONLY_MAX_CODE_LINES", "0"))
        )
    except ValueError:
        stage0_max_code_lines = 0

    if force_full:
        risk_tier = "full"
    elif code_lines_changed <= stage0_max_code_lines:
        risk_tier = "stage0_blocked" if stage0_blocking > 0 else "stage0_only"
    elif code_lines_changed <= LITE_SWARM_MAX_CODE_LINES:
        risk_tier = "lite"
    else:
        risk_tier = "full"

    return {
        "risk_tier": risk_tier,
        "code_files": code_files,
        "code_lines_changed": code_lines_changed,
        "stage0_blocking_count": stage0_blocking,
        "stage0_outputs": stage0_outputs,
    }


