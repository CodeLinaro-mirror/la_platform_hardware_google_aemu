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
"""Pure zero-I/O origin-keyed Stage 2 blocking candidate indexing helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

__PURE_ZERO_IO__: Final[bool] = True

DEFAULT_MAX_VERIFIER_CANDIDATES: Final[int] = 12
_ACTION_STRICTNESS: Final[Mapping[str, int]] = MappingProxyType({
    "drop": 0,
    "downgrade_warning": 1,
    "keep_blocking": 2,
})


def _require_non_neg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}.")
    return value


def _finding_to_prompt_dict(
    candidate_index: int,
    finding: Mapping[str, Any],
) -> dict[str, Any]:
    return dict(
        candidate_index=candidate_index,
        specialist=finding.get("specialist"),
        file=finding.get("file"),
        line=finding.get("line"),
        category=finding.get("category"),
        message=finding.get("message"),
        suggested_fix=finding.get("suggested_fix"),
    )


def _apply_decision_to_finding(
    finding: Mapping[str, Any],
    action: str,
) -> dict[str, Any] | None:
    if action == "drop":
        return None
    if action == "downgrade_warning":
        return {**finding, "severity": "warning"}
    return finding if isinstance(finding, dict) else dict(finding)


@dataclass(frozen=True)
class IndexedBlockingCandidate:
    """Immutable Stage 2 verifier candidate keyed by its origin ordinal."""

    origin_ordinal: int
    candidate_index: int
    finding: Mapping[str, Any]

    def __post_init__(self) -> None:
        _require_non_neg_int(self.origin_ordinal, "origin_ordinal")
        _require_non_neg_int(self.candidate_index, "candidate_index")
        if not isinstance(self.finding, Mapping):
            raise TypeError(
                f"finding must be a Mapping, got {type(self.finding).__name__}."
            )
        object.__setattr__(self, "finding",
                           MappingProxyType(dict(self.finding)))

    def to_prompt_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable prompt entry for the Stage 2 verifier."""
        return _finding_to_prompt_dict(self.candidate_index, self.finding)


def index_blocking_candidates(
    stage1_findings: Sequence[Mapping[str, Any]],
    *,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    priority_key: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[IndexedBlockingCandidate, ...]:
    """Indexes up to `max_candidates` non-stage0 `blocking` findings."""
    cap = _require_non_neg_int(max_candidates, "max_candidates")
    origin_items: list[tuple[int, Mapping[str, Any]]] = []
    ordinal = 0
    for finding in stage1_findings:
        if not isinstance(finding, Mapping):
            continue
        if finding.get("specialist") == "stage0-deterministic":
            continue
        if finding.get("severity") != "blocking":
            continue
        origin_items.append((ordinal, finding))
        ordinal += 1
    if priority_key is not None:
        origin_items.sort(key=lambda pair: priority_key(pair[1]))
    return tuple(
        IndexedBlockingCandidate(
            origin_ordinal=orig_ord,
            candidate_index=cand_idx,
            finding=finding,
        ) for cand_idx, (orig_ord, finding) in enumerate(origin_items[:cap]))


def index_specialist_output_candidates(
    specialist_outputs: Sequence[Mapping[str, Any]],
    *,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    priority_key: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[IndexedBlockingCandidate, ...]:
    """Flattens non-stage0 specialist outputs and indexes blocking findings."""
    flat: list[dict[str, Any]] = []
    for output in specialist_outputs:
        spec_name = str(output.get("specialist") or "")
        if spec_name == "stage0-deterministic":
            continue
        for raw_f in output.get("findings") or []:
            if isinstance(raw_f, Mapping):
                flat.append({**raw_f, "specialist": spec_name})
    return index_blocking_candidates(
        flat,
        max_candidates=max_candidates,
        priority_key=priority_key,
    )


def map_verifier_decisions_by_origin(
    verifier_result: Mapping[str, Any] | None,
    candidates: Sequence[IndexedBlockingCandidate],
) -> dict[int, tuple[str, str]]:
    """Maps verifier decisions conservatively by `origin_ordinal`.

    Unknown `candidate_index` values (including overflow indices beyond the
    audited slice) and booleans are ignored. Duplicate entries for the same
    `candidate_index` resolve to the strictest action
    (`keep_blocking` > `downgrade_warning` > `drop`), normalizing unknown
    actions to `keep_blocking`.
    """
    cand_to_origin: dict[int, int] = {}
    seen_origins: set[int] = set()
    for rec in candidates:
        if rec.candidate_index in cand_to_origin:
            raise ValueError(
                f"Duplicate candidate_index {rec.candidate_index} in "
                "indexed candidates.")
        if rec.origin_ordinal in seen_origins:
            raise ValueError(
                f"Duplicate origin_ordinal {rec.origin_ordinal} in "
                "indexed candidates.")
        cand_to_origin[rec.candidate_index] = rec.origin_ordinal
        seen_origins.add(rec.origin_ordinal)

    decisions_by_origin: dict[int, tuple[str, str]] = {}
    if not isinstance(verifier_result, Mapping):
        return decisions_by_origin
    raw_decisions = verifier_result.get("decisions")
    if not isinstance(raw_decisions, Sequence) or isinstance(
            raw_decisions, (str, bytes)):
        return decisions_by_origin
    for item in raw_decisions:
        if not isinstance(item, Mapping):
            continue
        raw_idx = item.get("candidate_index")
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            continue
        origin_ord = cand_to_origin.get(raw_idx)
        if origin_ord is None:
            continue
        raw_action = str(item.get("action") or "keep_blocking")
        action = (raw_action
                  if raw_action in _ACTION_STRICTNESS else "keep_blocking")
        reason = str(item.get("reason") or "")
        prev = decisions_by_origin.get(origin_ord)
        if (prev is None or
                _ACTION_STRICTNESS[action] > _ACTION_STRICTNESS[prev[0]]):
            decisions_by_origin[origin_ord] = (action, reason)
    return decisions_by_origin


def build_verifier_candidate_payload(
    blocking_candidates: Sequence[Mapping[str, Any] | IndexedBlockingCandidate],
) -> list[dict[str, Any]]:
    """Formats candidate findings or indexed records for verifier JSON prompt."""
    return [
        item.to_prompt_dict() if isinstance(item, IndexedBlockingCandidate) else
        _finding_to_prompt_dict(idx, item)
        for idx, item in enumerate(blocking_candidates)
    ]


def apply_decisions_to_findings(
    stage0_findings: Sequence[Mapping[str, Any]],
    stage1_findings: Sequence[Mapping[str, Any]],
    verifier_result: Mapping[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
) -> list[dict[str, Any]]:
    """Applies verifier decisions to flat findings, keeping overflow blocking."""
    candidates = (tuple(indexed_candidates) if indexed_candidates is not None
                  else index_blocking_candidates(stage1_findings,
                                                 max_candidates=max_candidates))
    decisions = map_verifier_decisions_by_origin(verifier_result, candidates)
    out: list[dict[str, Any]] = [
        f if isinstance(f, dict) else dict(f) for f in stage0_findings
    ]
    origin_ordinal = 0
    for finding in stage1_findings:
        if not isinstance(finding, Mapping):
            continue
        if finding.get("specialist") == "stage0-deterministic":
            continue
        if finding.get("severity") != "blocking":
            out.append(finding if isinstance(finding, dict) else dict(finding))
            continue
        action, _ = decisions.get(origin_ordinal, ("keep_blocking", ""))
        origin_ordinal += 1
        updated = _apply_decision_to_finding(finding, action)
        if updated is not None:
            out.append(updated)
    return out


def apply_decisions_to_specialist_outputs(
    specialist_outputs: Sequence[Mapping[str, Any]],
    verifier_result: Mapping[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
) -> list[dict[str, Any]]:
    """Applies verifier decisions per specialist output, keyed by origin."""
    candidates = (tuple(indexed_candidates) if indexed_candidates is not None
                  else index_specialist_output_candidates(
                      specialist_outputs, max_candidates=max_candidates))
    decisions = map_verifier_decisions_by_origin(verifier_result, candidates)
    updated: list[dict[str, Any]] = []
    origin_ordinal = 0
    for output in specialist_outputs:
        if str(output.get("specialist") or "") == "stage0-deterministic":
            updated.append(output if isinstance(output, dict) else dict(output))
            continue
        new_findings: list[dict[str, Any]] = []
        for raw_f in output.get("findings") or []:
            if not isinstance(raw_f, Mapping):
                continue
            if raw_f.get("severity") != "blocking":
                new_findings.append(
                    raw_f if isinstance(raw_f, dict) else dict(raw_f))
                continue
            action, _ = decisions.get(origin_ordinal, ("keep_blocking", ""))
            origin_ordinal += 1
            resolved = _apply_decision_to_finding(raw_f, action)
            if resolved is not None:
                new_findings.append(resolved)
        updated.append({
            **output,
            "finding_count": len(new_findings),
            "findings": new_findings,
        })
    return updated


__all__ = [
    "DEFAULT_MAX_VERIFIER_CANDIDATES",
    "IndexedBlockingCandidate",
    "apply_decisions_to_findings",
    "apply_decisions_to_specialist_outputs",
    "build_verifier_candidate_payload",
    "index_blocking_candidates",
    "index_specialist_output_candidates",
    "map_verifier_decisions_by_origin",
]
