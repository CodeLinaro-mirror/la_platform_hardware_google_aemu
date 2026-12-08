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
"""Helper checks for `B1` authoring provenance and `B2` carry-forward chains."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import FormalGateError
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.coverage_map_types import AnchorCheckResult
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.receipt_b1_b2 import compute_authoring_file_provenance
from lib.formal.receipt_b2_exemptions import (
    check_origin_per_file_dispositions,)
from lib.formal.receipt_codec import compute_receipt_sha256
from lib.formal.receipt_provenance_types import (
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
)
from lib.formal.receipt_result_types import ReceiptValidationIssue
from lib.formal.receipt_types import AuthoringFileReceipt, FormalProofReceipt

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class B2ValidationPolicy:
    """Bounded-traversal and reachability options for live validation."""

    anchor_checker: StateAnchorChecker = field(
        default_factory=StateAnchorChecker)
    check_origin_reachability: bool = True
    check_b2_dependency_parity: bool = True
    max_hops: int = MAX_DEP_HOPS
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES


def is_commit_reachable(
    commit_provider: CommitFileProvider,
    commit_sha: str,
) -> bool:
    """Returns True if `commit_sha` resolves to a local commit/tree."""
    obj_exists = getattr(commit_provider, "object_exists", None)
    if callable(obj_exists):
        return bool(obj_exists(f"{commit_sha}^{{commit}}"))
    try:
        commit_provider.build_tree_snapshot_view(commit_sha)
        return True
    except CommitFileProviderError:
        return False


def _issue(code: str,
           message: str,
           remediation: str,
           *,
           file_path: str = "",
           details: Mapping[str, Any] | None = None) -> ReceiptValidationIssue:
    return ReceiptValidationIssue(code=code,
                                  message=message,
                                  remediation=remediation,
                                  file_path=file_path,
                                  details=details or {})


def _disallow_b2(
    baseline: Any,
    receipt: FormalProofReceipt,
    decision: B2CarryForwardDecision,
    reason: str,
    paths: tuple[str, ...],
) -> B2CarryForwardDecision:
    return B2CarryForwardDecision(
        allowed=False,
        invalidation_reason=reason,
        conflicting_dependency_paths=paths,
        origin_parent_sha=baseline.origin_parent_sha,
        candidate_parent_sha=receipt.parent_sha,
        hop_count=decision.hop_count,
    )


def anchor_violations_to_issues(
    anchor_result: AnchorCheckResult,
    *,
    code_prefix: str = "ANCHOR_",
) -> list[ReceiptValidationIssue]:
    """Translates `AnchorViolation` records into `ReceiptValidationIssue`s."""
    return [
        ReceiptValidationIssue(
            code=f"{code_prefix}{v.code}",
            file_path=v.file_path,
            message=v.message,
            remediation=v.remediation,
            details=dict(v.details),
        ) for v in anchor_result.violations
    ]


def check_authoring_provenance_live(
    receipt: AuthoringFileReceipt,
    *,
    commit_provider: CommitFileProvider,
    commit_sha: str,
    policy: B2ValidationPolicy,
    diff_span: FileDiffLineSpans | None = None,
    hunks: Sequence[StatefulHunkSpan] | None = None,
    allow_unaudited_scope_deferral: bool = False,
) -> tuple[tuple[ReceiptValidationIssue, ...], AnchorCheckResult | None]:
    """Validates one `AuthoringFileReceipt` against `commit_provider`."""
    issues: list[ReceiptValidationIssue] = []
    prov = receipt.provenance
    try:
        live = compute_authoring_file_provenance(
            commit_provider,
            commit_sha,
            prov.rel_path,
            engine=prov.engine,
            old_path=prov.old_path,
            is_constant_state_reset=prov.is_constant_state_reset,
            has_domain_restriction=prov.has_domain_restriction,
            max_hops=policy.max_hops,
            max_package_siblings=policy.max_package_siblings,
            max_blob_bytes=policy.max_blob_bytes,
        )
    except FormalGateError as exc:
        issues.append(
            ReceiptValidationIssue(
                code="PROVENANCE_UNAVAILABLE",
                file_path=prov.rel_path,
                message=exc.message,
                remediation=exc.remediation or
                "Verify commit objects are available locally.",
            ))
        live = None
    if live is not None:
        mismatches = (
            (live.pre_blob_sha != prov.pre_blob_sha, "PRE_BLOB_SHA_MISMATCH",
             f"Cached pre_blob_sha {prov.pre_blob_sha!r} != commit "
             f"{commit_sha[:12]} {live.pre_blob_sha!r}.",
             "Re-run authoring formal verification."),
            (live.post_blob_sha_or_deleted != prov.post_blob_sha_or_deleted,
             "POST_BLOB_SHA_MISMATCH", f"Cached post_blob_sha_or_deleted "
             f"{prov.post_blob_sha_or_deleted!r} != live "
             f"{live.post_blob_sha_or_deleted!r}.",
             "Re-run authoring formal verification."),
            (live.dependency_tree_digest
             != prov.dependency_tree_digest, "DEPENDENCY_TREE_DIGEST_MISMATCH",
             f"Cached dependency_tree_digest drifted for {prov.rel_path!r} at "
             f"{commit_sha[:12]}.", "Re-verify after dependency updates."),
        )
        issues.extend(
            _issue(code, msg, fix, file_path=prov.rel_path)
            for cond, code, msg, fix in mismatches
            if cond
        )
    if (receipt.requires_stage2_scope_audit and
            not receipt.stage2_scope_audit_verified and
            not allow_unaudited_scope_deferral):
        issues.append(
            _issue(
                "UNAUDITED_STAGE2_SCOPE_REQUIRED",
                f"Authoring proof for {prov.rel_path!r} requires Stage-2 "
                "scope audit before B1 auto-promotion.",
                "Route proof through Stage-2 ExemptionVerifier.",
                file_path=prov.rel_path,
            ))
    anchor_res: AnchorCheckResult | None = None
    try:
        anchor_res = policy.anchor_checker.check_file_disposition(
            receipt.disposition,
            hunks=hunks,
            diff_span=diff_span,
            commit_provider=commit_provider,
            commit_sha=commit_sha,
        )
        if not anchor_res.passed:
            issues.extend(anchor_violations_to_issues(anchor_res))
    except (CommitFileProviderError, FormalGateError) as exc:
        issues.append(
            _issue("ANCHOR_PROVIDER_ERROR",
                   str(exc),
                   "Verify commit objects are readable.",
                   file_path=prov.rel_path))
    return tuple(issues), anchor_res


def _check_origin_receipt_match(
    receipt: FormalProofReceipt,
    b2: CarriedForwardReceiptProvenance,
    origin_receipt: FormalProofReceipt,
    *,
    anchor_checker: StateAnchorChecker,
    commit_provider: CommitFileProvider | None,
    origin_diffs_by_file: Mapping[str, FileDiffLineSpans] | None,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> list[ReceiptValidationIssue]:
    issues: list[ReceiptValidationIssue] = []
    baseline = b2.origin_baseline
    checks: tuple[tuple[bool, str, str, str], ...] = (
        (origin_receipt.b2_carry_forward
         is not None, "B2_ORIGIN_RECEIPT_NOT_DIRECT",
         "Supplied origin_receipt is itself carried forward.",
         "Pass the original direct B1/B3 receipt."),
        (origin_receipt.verified_mode == "advisory_unverified",
         "B2_ORIGIN_ADVISORY_UNVERIFIED",
         "origin_receipt has verified_mode='advisory_unverified'.",
         "Re-verify origin commit directly before carry-forward."),
        (origin_receipt.would_block_under_enforce, "B2_ORIGIN_WOULD_BLOCK",
         "origin_receipt is marked would_block_under_enforce=True.",
         "Resolve blocking findings on origin commit before carry-forward."),
        (origin_receipt.blocking_finding_count
         > 0, "B2_ORIGIN_BLOCKING_FINDINGS",
         f"origin_receipt records {origin_receipt.blocking_finding_count} "
         "blocking finding(s).", "Address blocking findings on origin commit."),
        (receipt.verified_mode
         not in (origin_receipt.verified_mode,
                 "advisory_unverified"), "B2_ORIGIN_MODE_MISMATCH",
         f"Carried verified_mode {receipt.verified_mode!r} cannot upgrade or "
         f"differ from origin verified_mode {origin_receipt.verified_mode!r}.",
         "Re-run direct verification instead of changing proof mode."),
        (frozenset(origin_receipt.coverage_map.files)
         != baseline.origin_stateful_files, "B2_ORIGIN_FILES_MISMATCH",
         "origin_receipt coverage_map files != baseline.origin_stateful_files.",
         "Re-run direct verification so origin baseline matches coverage_map."),
        (origin_receipt.commit_sha
         != baseline.origin_commit_sha, "B2_ORIGIN_COMMIT_MISMATCH",
         f"origin_receipt commit_sha {origin_receipt.commit_sha[:12]} != "
         f"baseline {baseline.origin_commit_sha[:12]}.",
         "Supply receipt for the exact origin SHA."),
        (origin_receipt.parent_sha
         != baseline.origin_parent_sha, "B2_ORIGIN_PARENT_MISMATCH",
         "origin_receipt parent_sha disagrees with baseline.",
         "Establish a fresh immutable origin baseline."),
    )
    for cond, code, msg, fix in checks:
        if cond:
            issues.append(_issue(code, msg, fix))
    actual_hash = compute_receipt_sha256(origin_receipt)
    if actual_hash != b2.origin_receipt_sha256:
        issues.append(
            _issue(
                "B2_ORIGIN_RECEIPT_HASH_MISMATCH",
                f"origin_receipt SHA-256 {actual_hash[:12]} != "
                f"recorded {b2.origin_receipt_sha256[:12]}.",
                "Re-run verification on origin commit.",
            ))
    for code, msg, fix, fp in check_origin_per_file_dispositions(
            receipt, origin_receipt, commit_provider=commit_provider,
            max_blob_bytes=max_blob_bytes):
        issues.append(_issue(code, msg, fix, file_path=fp))
    if origin_diffs_by_file is None or commit_provider is None:
        return issues
    try:
        orig_anchor = anchor_checker.check_coverage_map(
            origin_receipt.coverage_map,
            required_files=baseline.origin_stateful_files,
            diffs_by_file=origin_diffs_by_file,
            commit_provider=commit_provider,
            commit_sha=baseline.origin_commit_sha,
        )
        if not orig_anchor.passed:
            issues.extend(
                anchor_violations_to_issues(orig_anchor,
                                            code_prefix="B2_ORIGIN_ANCHOR_"))
    except (CommitFileProviderError, FormalGateError) as exc:
        issues.append(
            _issue("B2_ORIGIN_ANCHOR_ERROR", str(exc),
                   "Verify origin commit objects locally."))
    return issues


def _check_dependency_blob_parity(
    receipt: FormalProofReceipt,
    b2: CarriedForwardReceiptProvenance,
    *,
    expected_sha: str,
    policy: B2ValidationPolicy,
    commit_provider: CommitFileProvider,
    decision: B2CarryForwardDecision,
) -> tuple[B2CarryForwardDecision, list[ReceiptValidationIssue]]:
    issues: list[ReceiptValidationIssue] = []
    baseline = b2.origin_baseline
    dep_paths = sorted((baseline.origin_stateful_deps - {DEP_CAP_EXCEEDED}) -
                       baseline.origin_stateful_files)
    if not dep_paths:
        return decision, issues
    if not is_commit_reachable(commit_provider, baseline.origin_commit_sha):
        if not policy.check_origin_reachability:
            issues.append(
                _issue(
                    "B2_DEPENDENCY_CHECK_ERROR",
                    f"Origin commit {baseline.origin_commit_sha[:12]} "
                    "is unreachable for dependency parity check.",
                    "Fetch/unshallow origin commit or re-verify.",
                ))
        return decision, issues
    try:
        orig_snap = commit_provider.build_tree_snapshot_view(
            baseline.origin_commit_sha, max_blob_bytes=policy.max_blob_bytes)
        cand_snap = commit_provider.build_tree_snapshot_view(
            expected_sha, max_blob_bytes=policy.max_blob_bytes)
    except CommitFileProviderError as exc:
        issues.append(
            _issue("B2_DEPENDENCY_CHECK_ERROR",
                   f"Dependency blob parity check failed: {exc}",
                   "Verify origin and candidate commits are readable."))
        return decision, issues
    missing_oids: list[str] = []
    changed: list[str] = []
    for p in dep_paths:
        o_oid, c_oid = orig_snap.blob_oids.get(p), cand_snap.blob_oids.get(p)
        if o_oid is None or c_oid is None:
            missing_oids.append(p)
        elif o_oid != c_oid:
            changed.append(p)
    if missing_oids:
        issues.append(
            _issue("B2_DEPENDENCY_CHECK_ERROR",
                   f"Missing/unreadable dependency OIDs: {missing_oids}.",
                   "Ensure dependency blobs are readable/within cap.",
                   details={"missing_oid_paths": missing_oids}))
    if changed:
        issues.append(
            _issue("B2_DEPENDENCY_DRIFT",
                   f"Dependency content drifted: {changed}.",
                   "Invalidate B2 carry-forward and re-verify.",
                   details={"conflicting_paths": changed}))
    if not missing_oids and not changed:
        return decision, issues
    bad = tuple(sorted(set(missing_oids) | set(changed)))
    reason = ("Stateful dependency blob content diverged."
              if changed else "Dependency blob OID missing or unreadable.")
    return _disallow_b2(baseline, receipt, decision, reason, bad), issues


def validate_b2_provenance(
    receipt: FormalProofReceipt,
    b2: CarriedForwardReceiptProvenance,
    *,
    expected_sha: str,
    policy: B2ValidationPolicy,
    commit_provider: CommitFileProvider | None = None,
    origin_receipt: FormalProofReceipt | None = None,
    origin_diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
    verified_authoring_files: Iterable[str] = (),
) -> tuple[B2CarryForwardDecision, tuple[ReceiptValidationIssue, ...]]:
    """Validates `CarriedForwardReceiptProvenance` against live Git objects."""
    issues: list[ReceiptValidationIssue] = []
    decision = b2.carry_decision
    baseline = b2.origin_baseline
    if not decision.allowed:
        issues.append(
            _issue("B2_CARRY_FORWARD_DISALLOWED",
                   f"Carry-forward rejected: {decision.invalidation_reason}",
                   "Re-run direct verification on candidate SHA."))
    if baseline.has_dep_cap_exceeded:
        issues.append(
            _issue("B2_DEP_CAP_EXCEEDED",
                   f"Origin baseline includes {DEP_CAP_EXCEEDED!r}.",
                   "Re-run direct formal verification."))
    missing = sorted(baseline.origin_stateful_files -
                     set(receipt.coverage_map.files))
    for fp in missing:
        issues.append(
            _issue("B2_MISSING_ORIGIN_STATEFUL_FILE",
                   f"Origin stateful file {fp!r} missing in coverage_map.",
                   "Include remapped disposition for all origin files.",
                   file_path=fp))
    auth_set = frozenset(verified_authoring_files)
    extra = sorted((set(receipt.coverage_map.files) -
                    baseline.origin_stateful_files) - auth_set)
    for fp in extra:
        issues.append(
            _issue(
                "B2_UNATTESTED_EXTRA_FILE",
                f"File {fp!r} in B2 coverage_map is absent from "
                "origin_stateful_files without verified authoring provenance.",
                "Re-run direct verification or attach verified authoring "
                "provenance.",
                file_path=fp,
            ))
    if commit_provider is not None and policy.check_origin_reachability:
        if not is_commit_reachable(commit_provider, baseline.origin_commit_sha):
            issues.append(
                _issue(
                    "B2_ORIGIN_COMMIT_UNREACHABLE",
                    f"Origin commit {baseline.origin_commit_sha[:12]} "
                    "is unreachable locally.",
                    "Fetch/unshallow origin commit or re-verify.",
                ))
        if (baseline.origin_parent_sha is not None and not is_commit_reachable(
                commit_provider, baseline.origin_parent_sha)):
            issues.append(
                _issue(
                    "B2_ORIGIN_PARENT_UNREACHABLE",
                    f"Origin parent {baseline.origin_parent_sha[:12]} "
                    "is unreachable locally.",
                    "Fetch/unshallow origin parent commit.",
                ))
    live_deps: frozenset[str] | None = None
    if (commit_provider is not None and policy.check_b2_dependency_parity and
            baseline.origin_stateful_files):
        try:
            live_deps = commit_provider.stateful_dependency_paths(
                expected_sha,
                baseline.origin_stateful_files,
                max_hops=policy.max_hops,
                max_package_siblings=policy.max_package_siblings,
                include_cap_marker=True,
                max_blob_bytes=policy.max_blob_bytes,
            )
        except CommitFileProviderError as exc:
            issues.append(
                _issue("B2_DEPENDENCY_CHECK_ERROR",
                       f"Dependency closure check failed: {exc}",
                       "Verify candidate commit is readable."))
    if live_deps is not None and live_deps != baseline.origin_stateful_deps:
        delta = tuple(sorted(live_deps ^ baseline.origin_stateful_deps))
        issues.append(
            _issue("B2_DEPENDENCY_DRIFT",
                   f"Dependency closure drifted: {list(delta)}.",
                   "Invalidate B2 carry-forward and re-verify.",
                   details={"conflicting_paths": list(delta)}))
        decision = _disallow_b2(
            baseline, receipt, decision,
            "Stateful dependency path set diverged.", delta)
    elif live_deps is not None and commit_provider is not None:
        decision, blob_issues = _check_dependency_blob_parity(
            receipt,
            b2,
            expected_sha=expected_sha,
            policy=policy,
            commit_provider=commit_provider,
            decision=decision,
        )
        issues.extend(blob_issues)
    if origin_receipt is not None:
        issues.extend(_check_origin_receipt_match(
            receipt, b2, origin_receipt, anchor_checker=policy.anchor_checker,
            commit_provider=commit_provider,
            origin_diffs_by_file=origin_diffs_by_file,
            max_blob_bytes=policy.max_blob_bytes))
    return decision, tuple(issues)


__all__ = (
    "B2ValidationPolicy anchor_violations_to_issues "
    "check_authoring_provenance_live is_commit_reachable "
    "validate_b2_provenance").split()
