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
"""Pure segment validators for `upload_guardrails.py` and `guardrails.py`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Optional

from commands.harness.upload_sibling_policy import (
    UploadSegmentKind,
    contains_actor_policy_flag,
    extract_windows_cd_slash_d_target,
    is_absolute_path_literal,
    is_static_cd_builtin,
    is_sudo_protected_executable,
    normalize_exe_base,
    strip_emu_cli_globals,
    token_is_dynamic,
)
from core.actor_policy import (
    ActorPolicy,
    is_role_agent_principal,
    resolve_actor_policy,
)
from core.git_argv import DEFAULT_PUSH_OPTION_POLICY, resolve_pure_path
from core.shell_lexer import QuoteKind, ShellToken
from core.shell_segments import (
    ScannedShellSegment,
    iter_normalized_shell_segments,
)

PRE_UPLOAD_GATE_PREFIX: Final[str] = (
    "Blocked by AEMU Harness Pre-Upload Review-Swarm Gate")


def _unquoted_git_token_prefix(tok: ShellToken) -> str:
    """Extracts static unquoted prefix of `tok` before first dynamic part."""
    if not tok.parts:
        return tok.raw_text.lstrip("\"'")
    chunks: list[str] = []
    for part in tok.parts:
        if part.kind in (QuoteKind.UNQUOTED, QuoteKind.SINGLE,
                         QuoteKind.ANSI_C, QuoteKind.BACKSLASH):
            if part.literal_value is None:
                break
            chunks.append(part.literal_value)
        elif part.kind == QuoteKind.DOUBLE:
            if part.literal_value is not None:
                chunks.append(part.literal_value)
                continue
            if part.raw_text.startswith('"'):
                body = part.raw_text[1:]
                stops = [len(body)]
                for marker in ("$", "`", "\\"):
                    pos = body.find(marker)
                    if pos >= 0:
                        stops.append(pos)
                chunks.append(body[:min(stops)])
            break
        else:
            break
    return "".join(chunks)


def check_git_global_dynamic_tokens(seg: ScannedShellSegment) -> str | None:
    """Rejects dynamic expansions inside `git` `-c`/`--git-dir`/`-C` flags."""
    if seg.parsed_git is None:
        return None
    val_flags = {"-c", "-C", "--git-dir", "--work-tree", "--config-env"}
    args = seg.arg_tokens
    idx = 0
    while idx < len(args):
        tok = args[idx]
        lit = tok.unquoted_literal_value
        raw = tok.raw_text
        if lit == "--":
            break
        if tok.has_dynamic_expansion or lit is None:
            if _unquoted_git_token_prefix(tok).startswith("-"):
                return ("Dynamic expansion inside git global option "
                        f"{raw!r} is prohibited.")
            idx += 1
            continue
        if not lit.startswith("-"):
            break
        if lit in val_flags and idx + 1 < len(args):
            nxt = args[idx + 1]
            if token_is_dynamic(nxt):
                return ("Dynamic expansion in operand for git option "
                        f"{lit!r} ({nxt.raw_text!r}) is prohibited.")
            idx += 2
            continue
        idx += 1
    return None


def check_git_role_email_override(
    seg: ScannedShellSegment,
    actor_policy: ActorPolicy,
) -> str | None:
    """Blocks spoofing a role-agent `user.email` under human/ambiguous mode."""
    if actor_policy.can_mutate_remote or seg.parsed_git is None:
        return None
    email = seg.parsed_git.user_email_override
    if email and is_role_agent_principal(email):
        return (f"Disallowed role-agent 'user.email' override {email!r} under "
                f"actor {actor_policy.actor_kind.value!r}.")
    return None


def git_segment_has_explicit_abs_repo(seg: ScannedShellSegment) -> bool:
    """Returns True if `git` sets an explicit absolute `-C`/`--git-dir`."""
    if seg.parsed_git is None:
        return False
    env_gd = seg.env_overrides.get("GIT_DIR")
    if env_gd and is_absolute_path_literal(env_gd):
        return True
    args = seg.arg_tokens
    idx = 0
    while idx < len(args):
        tok = args[idx]
        lit = tok.unquoted_literal_value
        if lit is None or not lit.startswith("-"):
            break
        if lit in ("-C", "--git-dir") and idx + 1 < len(args):
            nxt = args[idx + 1]
            if not token_is_dynamic(nxt) and is_absolute_path_literal(
                    nxt.unquoted_literal_value or ""):
                return True
            idx += 2
            continue
        if lit.startswith("-C") and len(lit) > 2:
            if is_absolute_path_literal(lit[2:]):
                return True
        if lit.startswith("--git-dir="):
            if is_absolute_path_literal(lit.split("=", 1)[1]):
                return True
        idx += 1
    return False


def track_windows_cd_shadow(
    segs: Sequence[ScannedShellSegment],
    base_cwd: str,
) -> list[tuple[str, bool]]:
    """Computes `(effective_cwd, is_cwd_tainted)` handling `cmd.exe` `cd /d`."""
    win_cwd: str | None = None
    seen_real_taint = False
    out: list[tuple[str, bool]] = []
    for seg in segs:
        if seg.cwd_is_tainted:
            if win_cwd is not None and not seen_real_taint:
                out.append((win_cwd, False))
            else:
                out.append((seg.command_cwd, True))
        else:
            seen_real_taint = False
            win_cwd = None
            out.append((seg.command_cwd, False))
        if seg.depth == 0 and seg.subshell_depth == 0 and not seg.in_case_arm:
            win_target = extract_windows_cd_slash_d_target(seg)
            if win_target is not None:
                if seg.separator_before in ("||", "&&"):
                    win_cwd = None
                    seen_real_taint = True
                elif not seen_real_taint:
                    cur_base = win_cwd if win_cwd is not None else seg.command_cwd
                    win_cwd = resolve_pure_path(cur_base or base_cwd, win_target)
            elif normalize_exe_base(seg.executable) in ("cd", "pushd", "popd"):
                ok, _ = is_static_cd_builtin(seg)
                if not ok or seg.cwd_is_tainted:
                    win_cwd = None
                    seen_real_taint = True
    return out


def check_common_segment_security(
    seg: ScannedShellSegment,
    prefix: str,
) -> tuple[bool, Optional[str]]:
    """Runs shared fail-closed segment checks; returns `(should_eval, err)`."""
    if seg.exceeded_max_depth:
        return (False,
                f"{prefix}: Shell nesting/substitution depth exceeded maximum "
                "limit; failing closed.")
    if seg.is_lookup_query:
        return (False, None)
    if seg.is_assignment_only:
        if seg.env_is_tainted:
            return (False,
                    f"{prefix}: Tainted or incomplete security environment "
                    f"assignment in {seg.raw_text.strip()!r}.")
        return (False, None)
    if seg.is_compound_header:
        return (False, None)
    if seg.command_head is not None and (
            seg.command_head.has_dynamic_expansion or
            seg.command_head.literal_value is None):
        return (False,
                f"{prefix}: Dynamic command-head expansion "
                f"{seg.command_head.raw_text!r} is prohibited.")
    if seg.wrapped_by_sudo and is_sudo_protected_executable(seg.executable):
        return (False,
                f"{prefix}: Wrapping {seg.executable!r} with 'sudo' is "
                "prohibited.")
    if seg.is_indirect_exec:
        detail = (seg.indirect_exec_reasons[0] if seg.indirect_exec_reasons else
                  f"Indirect execution in {seg.raw_text.strip()!r}.")
        return (False, f"{prefix}: {detail}")
    if seg.env_is_tainted:
        return (False,
                f"{prefix}: Tainted or incomplete security environment state "
                f"in {seg.raw_text.strip()!r}.")
    if contains_actor_policy_flag(seg.argv[1:]):
        return (False,
                f"{prefix}: Passing '--actor-policy' override flag is "
                "prohibited; actor policy is derived strictly from kernel UID "
                "and active credentials.")
    return (True, None)


def check_global_segment_security(
    seg: ScannedShellSegment,
    actor_policy: ActorPolicy,
) -> Optional[str]:
    """Fail-closed checks evaluated on EVERY segment even without an upload."""
    should_eval, err = check_common_segment_security(
        seg, PRE_UPLOAD_GATE_PREFIX)
    if err is not None:
        return err
    if not should_eval:
        return None
    if seg.parsed_git is not None:
        pg = seg.parsed_git
        if pg.is_prohibited_remote_plumbing:
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Prohibited git remote "
                    f"plumbing subcommand {pg.subcommand!r}.")
        dyn_err = check_git_global_dynamic_tokens(seg)
        if dyn_err is not None:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dyn_err}"
        if pg.has_unsafe_config_override:
            msg = (pg.unsafe_config_reasons[0] if pg.unsafe_config_reasons else
                   "Unsafe git configuration override.")
            return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
        role_err = check_git_role_email_override(seg, actor_policy)
        if role_err is not None:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {role_err}"
    if seg.parsed_repo is not None and seg.parsed_repo.has_unknown_flag_or_alias:
        pr = seg.parsed_repo
        msg = (pr.unknown_reasons[0]
               if pr.unknown_reasons else "Unrecognized 'repo' flag or alias.")
        return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
    return None


def extract_emu_repo_arg(args: Sequence[str]) -> Optional[str]:
    """Extracts `--repo` / `--repo-dir` value from `emu-dev-cli` argv."""
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("--repo", "--repo-dir") and idx + 1 < len(args):
            return args[idx + 1]
        if tok.startswith(("--repo=", "--repo-dir=")):
            return tok.split("=", 1)[1]
        idx += 1
    return None


def _extract_emu_push_options(args: Sequence[str]) -> list[str]:
    """Collects `-o`/`--push-option`/`--label`/`-l` on `emu-dev-cli upload`."""
    opts: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("-o", "--push-option") and idx + 1 < len(args):
            opts.append(args[idx + 1])
            idx += 2
        elif tok.startswith("--push-option="):
            opts.append(tok.split("=", 1)[1])
            idx += 1
        elif tok.startswith("-o") and len(tok) > 2:
            opts.append(tok[2:])
            idx += 1
        elif tok in ("-l", "--label") and idx + 1 < len(args):
            opts.append(f"label={args[idx + 1]}")
            idx += 2
        elif tok.startswith("--label="):
            opts.append(f"label={tok.split('=', 1)[1]}")
            idx += 1
        elif tok.startswith("-l") and len(tok) > 2:
            opts.append(f"label={tok[2:]}")
            idx += 1
        else:
            idx += 1
    return opts


def validate_upload_segment(
    seg: ScannedShellSegment,
    kind: UploadSegmentKind,
    cwd_tainted: bool,
    actor_policy: ActorPolicy,
) -> Optional[str]:
    """Validates one upload segment's flags, refspecs, push options, & taint."""
    for tok in seg.arg_tokens:
        if token_is_dynamic(tok):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Dynamic argument "
                    f"{tok.raw_text!r} in {kind.value!r} upload is prohibited.")

    if kind == UploadSegmentKind.GIT_PUSH:
        assert seg.parsed_git is not None
        pg = seg.parsed_git
        if pg.has_prohibited_push_mode:
            msg = (pg.prohibited_push_reasons[0] if pg.prohibited_push_reasons
                   else "Prohibited 'git push' mode or refspec.")
            return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
        for spec in pg.refspecs:
            if spec.is_prohibited:
                return (f"{PRE_UPLOAD_GATE_PREFIX}: Prohibited push refspec "
                        f"{spec.raw!r}.")
        dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(pg, actor_policy)
        if not dec.allowed:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dec.reasons[0]}"
        if cwd_tainted and not git_segment_has_explicit_abs_repo(seg):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify relative or "
                    "implicit 'git push' target after a tainted directory "
                    "change.")
        return None

    if kind == UploadSegmentKind.REPO_UPLOAD:
        assert seg.parsed_repo is not None
        pr = seg.parsed_repo
        dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(pr, actor_policy)
        if not dec.allowed:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dec.reasons[0]}"
        has_abs_proj = bool(pr.projects) and all(
            is_absolute_path_literal(p) for p in pr.projects)
        if cwd_tainted and not has_abs_proj:
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify relative or "
                    "implicit 'repo upload' target after a tainted directory "
                    "change.")
        return None

    rem, _ = strip_emu_cli_globals(seg.argv[1:])
    if kind in (UploadSegmentKind.EMU_GERRIT_UPLOAD,
                UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
                UploadSegmentKind.EMU_TIDY_UPLOAD):
        extra_opts = _extract_emu_push_options(rem)
        if extra_opts:
            dec = DEFAULT_PUSH_OPTION_POLICY.evaluate(
                extra_opts, can_mutate_remote=actor_policy.can_mutate_remote)
            if not dec.allowed:
                return f"{PRE_UPLOAD_GATE_PREFIX}: {dec.reasons[0]}"
        repo_arg = extract_emu_repo_arg(rem)
        if cwd_tainted and not (repo_arg and
                                is_absolute_path_literal(repo_arg)):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify implicit "
                    "upload target after a tainted directory change.")
        return None

    if cwd_tainted:
        return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify 'mise' upload "
                "target after a tainted directory change.")
    return None


def check_commit_segment_security(
    command: str,
    *,
    block_prefix: str,
    initial_cwd: str,
    actor_policy: Optional[ActorPolicy] = None,
    segments: Optional[Sequence[ScannedShellSegment]] = None,
) -> Optional[tuple[bool, str]]:
    """Checks taint, unsafe config, dynamic flags, and role-email spoofing."""
    segs = (tuple(segments) if segments is not None else tuple(
        iter_normalized_shell_segments(command, initial_cwd=initial_cwd)))
    policy = actor_policy if actor_policy is not None else resolve_actor_policy(
    )
    cwd_states = track_windows_cd_shadow(segs, initial_cwd)
    for idx, seg in enumerate(segs):
        if seg.parsed_git is None:
            continue
        pg = seg.parsed_git
        dyn_err = check_git_global_dynamic_tokens(seg)
        if dyn_err is not None:
            return (False, f"{block_prefix}: {dyn_err}")
        if pg.subcommand.lower() != "commit" or pg.is_help_or_query:
            continue
        if seg.env_is_tainted:
            return (False,
                    f"{block_prefix}: Tainted security environment variable "
                    "state on 'git commit'.")
        if pg.has_unsafe_config_override:
            msg = (pg.unsafe_config_reasons[0] if pg.unsafe_config_reasons else
                   "Unsafe git config override on 'git commit'.")
            return (False, f"{block_prefix}: {msg}")
        role_err = check_git_role_email_override(seg, policy)
        if role_err is not None:
            return (False, f"{block_prefix}: {role_err}")
        _, is_tainted = cwd_states[idx]
        if is_tainted and not git_segment_has_explicit_abs_repo(seg):
            return (False,
                    f"{block_prefix}: Cannot verify relative or implicit "
                    "'git commit' repo path after a tainted directory change.")
    return None
