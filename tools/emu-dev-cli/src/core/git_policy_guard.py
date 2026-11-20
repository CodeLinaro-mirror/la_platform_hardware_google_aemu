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
"""Enforcement guardrails for `ProdGitService.run_git` (`:emu_core`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import threading
from typing import Final

from core.actor_policy import (
    ActorPolicy,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    PrePushHook,
    ROLE_AGENT_PREFIXES,
    is_role_agent_principal,
    resolve_actor_policy,
)
from core.errors import AuthError, ExecutionError
from core.git_argv import (
    DEFAULT_PUSH_OPTION_POLICY,
    ParsedGitInvocation,
    PushOptionPolicy,
    parse_git_argv,
)
from core.git_argv_config import (
    consume_short_opt_value,
    normalize_git_config_key,
)
from core.git_argv_subcmds import (
    _COMMIT_ALL_LONG_FLAGS,
    _COMMIT_SHORT_VALUE_CHARS,
    _COMMIT_VALUE_LONG_FLAGS,
    _CONFIG_QUERY_LONG_FLAGS,
    _CONFIG_VALUE_LONG_FLAGS,
    _resolve_long_prefix,
)

_SAFE_AMBIENT_GIT_EDITORS: Final[frozenset[str]] = frozenset(
    {"", "false", "true", ":"})
_EMAIL_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {"EMAIL", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"})
_EMAIL_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {"user.email", "author.email", "committer.email"})
_CONFIG_NON_WRITE_FLAGS: Final[frozenset[str]] = _CONFIG_QUERY_LONG_FLAGS | frozenset(
    {"--unset", "--unset-all", "--rename-section", "--remove-section",
     "--edit", "-e", "-l"})
_CONFIG_NON_WRITE_SUBCMDS: Final[frozenset[str]] = frozenset(
    {"edit", "get", "list", "remove-section", "rename-section", "unset"})
_CONFIG_EXTRA_VALUE_LONG_FLAGS: Final[frozenset[str]] = (
    _CONFIG_VALUE_LONG_FLAGS | frozenset({"--comment", "--value"}))
_GLOBAL_VALUE_LONG_FLAGS: Final[frozenset[str]] = frozenset(
    {"--attr-source", "--config-env", "--git-dir", "--namespace",
     "--super-prefix", "--work-tree"})
_GLOBAL_VALUE_SHORT_FLAGS: Final[frozenset[str]] = frozenset({"-C", "-c"})
_ANGLE_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"<([^<>]+)>")


def _extract_git_env_subset(
    env: Mapping[str, str] | None,) -> tuple[dict[str, str], Mapping[str, str]]:
    """Returns `(git_env_for_parser, effective_env)` filtering to `GIT_*` keys.

    Filters out unrelated keys (e.g., `http_proxy` / `HTTP_PROXY`) so case-fold
    collision checks run solely on `GIT_*` variables while still catching
    duplicates like `git_dir` / `GIT_DIR`. When `env is None`, inspects the
    ambient `os.environ` `GIT_*` slice and permits a single non-duplicate
    non-executing `GIT_EDITOR` sentinel (`""`, `"false"`, `"true"`, `":"`).
    """
    is_ambient = env is None
    effective: Mapping[str, str] = os.environ if is_ambient else env
    git_env: dict[str, str] = {}
    editor_keys: list[str] = []
    for raw_k, raw_v in effective.items():
        key = str(raw_k)
        up = key.upper()
        if not up.startswith("GIT_"):
            continue
        val = str(raw_v)
        git_env[key] = val
        if up == "GIT_EDITOR":
            editor_keys.append(key)
    if (is_ambient and len(editor_keys) == 1 and
            git_env[editor_keys[0]].strip() in _SAFE_AMBIENT_GIT_EDITORS):
        del git_env[editor_keys[0]]
    return git_env, effective


def _matches_role_prefix(token: str) -> bool:
    cleaned = token.strip().strip("\"'<>").strip()
    if not cleaned:
        return False
    local = cleaned.split("@", 1)[0].strip().strip("\"'<>").strip().lower()
    return local.startswith(ROLE_AGENT_PREFIXES)


def is_role_agent_email_value(raw: str | None) -> bool:
    """Returns True if `raw` matches a role-agent identity prefix.

    Checks bare, `+`-tagged, angle-bracketed (`Name <addr>`), quoted, and
    overlong email strings without rejecting `>128`-char local parts.
    """
    if not raw:
        return False
    text = str(raw).strip()
    if not text:
        return False
    if _matches_role_prefix(text):
        return True
    for inner in _ANGLE_EMAIL_RE.findall(text):
        if _matches_role_prefix(inner):
            return True
    if "<" in text and _matches_role_prefix(text.split("<", 1)[1]):
        return True
    return is_role_agent_principal(text)


def _post_subcommand_args(args: Sequence[str], subcmd: str) -> list[str]:
    """Returns tokens strictly after the git subcommand name."""
    tokens = [str(a) for a in args]
    idx = 0
    target = subcmd.lower()
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            return []
        if tok.startswith("--"):
            head = tok.split("=", 1)[0]
            if head in _GLOBAL_VALUE_LONG_FLAGS and "=" not in tok:
                idx += 2
                continue
            idx += 1
            continue
        if tok.startswith("-") and tok != "-":
            if tok in _GLOBAL_VALUE_SHORT_FLAGS:
                idx += 2
                continue
            idx += 1
            continue
        if tok.lower() == target:
            return tokens[idx + 1:]
        return []
    return []


def _find_commit_author_values(args: Sequence[str]) -> list[str]:
    """Extracts `--author` values including abbreviated `parse-options` prefixes."""
    found: list[str] = []
    tokens = _post_subcommand_args(args, "commit")
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok.startswith("--"):
            head = tok.split("=", 1)[0]
            has_eq = "=" in tok
            resolved = _resolve_long_prefix(head, _COMMIT_ALL_LONG_FLAGS)
            if resolved == "--author":
                if has_eq:
                    found.append(tok.split("=", 1)[1])
                elif idx + 1 < len(tokens):
                    found.append(tokens[idx + 1])
                    idx += 1
            elif resolved in _COMMIT_VALUE_LONG_FLAGS and not has_eq:
                if idx + 1 < len(tokens):
                    idx += 1
            idx += 1
            continue
        if tok.startswith("-") and tok != "-":
            chars, step = tok[1:], 1
            for pos, ch in enumerate(chars):
                if ch in _COMMIT_SHORT_VALUE_CHARS:
                    _, step = consume_short_opt_value(chars, pos, tokens, idx)
                    break
            idx += step
            continue
        idx += 1
    return found


def _extract_config_write_kv(args: Sequence[str]) -> tuple[str, str] | None:
    """Returns `(key, value)` for a mutating `git config` call, or `None`."""
    tokens = _post_subcommand_args(args, "config")
    pos: list[str] = []
    after_dd = False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            pos.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_dd = True
            idx += 1
            continue
        if tok.startswith("--"):
            head = tok.split("=", 1)[0]
            if head in _CONFIG_NON_WRITE_FLAGS:
                return None
            if head in _CONFIG_EXTRA_VALUE_LONG_FLAGS and "=" not in tok:
                idx += 2
                continue
            idx += 1
            continue
        if tok in _CONFIG_NON_WRITE_FLAGS:
            return None
        chars, step = tok[1:], 1
        for ch_idx, ch in enumerate(chars):
            if ch in ("l", "e"):
                return None
            if ch == "f":
                _, step = consume_short_opt_value(chars, ch_idx, tokens, idx)
                break
        idx += step
    if not pos:
        return None
    head_sub = pos[0].strip().lower()
    if head_sub in _CONFIG_NON_WRITE_SUBCMDS:
        return None
    if head_sub == "set":
        pos = pos[1:]
    if len(pos) < 2:
        return None
    return pos[0], pos[1]


def _is_identity_email_key(raw_key: str) -> str | None:
    norm = normalize_git_config_key(raw_key)
    if norm is None or norm[1]:
        return None
    canon = f"{norm[0]}.{norm[2]}"
    return canon if canon in _EMAIL_CONFIG_KEYS else None


def _collect_role_agent_email_overrides(
    args: Sequence[str],
    parsed: ParsedGitInvocation,
    effective_env: Mapping[str, str],
) -> list[tuple[str, str]]:
    """Collects any role-agent email values supplied via config, env, or args."""
    hits: list[tuple[str, str]] = []
    for raw_key, raw_val in parsed.config_entries:
        canon = _is_identity_email_key(raw_key)
        if (canon is not None and raw_val is not None and
                is_role_agent_email_value(raw_val)):
            hits.append((canon, raw_val))
    if (parsed.user_email_override is not None and
            is_role_agent_email_value(parsed.user_email_override) and
            not any(src == "user.email" and val == parsed.user_email_override
                    for src, val in hits)):
        hits.append(("user.email", parsed.user_email_override))

    for raw_k, raw_v in effective_env.items():
        up = str(raw_k).upper()
        if up in _EMAIL_ENV_KEYS:
            val = str(raw_v)
            if is_role_agent_email_value(val):
                hits.append((up, val))

    subcmd = parsed.subcommand.lower()
    if subcmd == "config" and not parsed.is_help_or_query:
        kv = _extract_config_write_kv(args)
        if kv is not None:
            canon = _is_identity_email_key(kv[0])
            if canon is not None and is_role_agent_email_value(kv[1]):
                hits.append((f"git config {canon}", kv[1]))
    elif subcmd == "commit" and not parsed.is_help_or_query:
        for val in _find_commit_author_values(args):
            if is_role_agent_email_value(val):
                hits.append(("git commit --author", val))
    return hits


def build_gerrit_push_args(
        remote: str,
        ref: str,
        target_branch: str,
        *,
        topic: str | None = None,
        notify: str = "OWNER",
        presubmit_ready: bool = False,
        extra_options: Sequence[str] = (),
) -> list[str]:
    """Constructs `git push` argv for `refs/for/<target_branch>`."""
    cmd = ["push", remote, f"{ref}:refs/for/{target_branch}"]
    options: list[str] = []
    if notify:
        options.append(f"notify={notify}")
    options.append("nokeycheck")
    if topic:
        options.append(f"topic={topic}")
    if presubmit_ready:
        options.append("l=Presubmit-Ready+1")
    for opt in extra_options:
        if opt and opt not in options:
            options.append(opt)
    for opt in options:
        cmd.extend(["-o", opt])
    return cmd


def enforce_git_invocation_policy(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    actor_policy: ActorPolicy | None = None,
    pre_push_hook: PrePushHook | None = None,
    push_option_policy: PushOptionPolicy | None = None,
    hook_state: threading.local | None = None,
) -> ParsedGitInvocation:
    """Validates a `git` invocation against `parse_git_argv` & `ActorPolicy`.

    Blocks prohibited remote plumbing (`send-pack`, `http-push`, `receive-pack`,
    `daemon`), unsafe config/env overrides (including `--receive-pack` and
    `--exec` plus ambient `os.environ` `GIT_*` overrides when `env is None`),
    role-agent email spoofing (`-c user.email`, `GIT_CONFIG_*`,
    `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_EMAIL`, `EMAIL`, `git config user.email`,
    `git commit --author`) under restricted actors, prohibited push modes, and
    disallowed Gerrit push options. Invokes `pre_push_hook` at most once for
    non-dry-run pushes.
    """
    git_env, effective_env = _extract_git_env_subset(env)
    parsed = parse_git_argv(
        args,
        command_cwd=str(cwd) if cwd is not None else ".",
        env_overrides=git_env or None,
    )
    if parsed.is_prohibited_remote_plumbing:
        raise ExecutionError(
            f"Blocked prohibited Git remote plumbing subcommand "
            f"{parsed.subcommand!r} for {parsed.repo_identity_path!r}.",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Use standard 'git push <remote> <src>:refs/for/<branch>' "
                "instead of direct wire-protocol plumbing commands."),
            details={
                "subcommand": parsed.subcommand,
                "repo_identity_path": parsed.repo_identity_path,
            },
        )
    if parsed.has_unsafe_config_override:
        detail = "; ".join(parsed.unsafe_config_reasons)
        raise ExecutionError(
            f"Blocked unsafe Git configuration or command override: {detail}",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Remove non-allowlisted '-c' entries, unsafe GIT_* environment "
                "overrides, '--config-env', '--exec-path=', '--receive-pack', "
                "and '--exec'."),
            details={
                "subcommand": parsed.subcommand,
                "repo_identity_path": parsed.repo_identity_path,
                "reasons": list(parsed.unsafe_config_reasons),
            },
        )

    is_push = (parsed.subcommand.lower() == "push" and
               not parsed.is_help_or_query)
    role_email_hits = _collect_role_agent_email_overrides(
        args, parsed, effective_env)
    if not is_push and not role_email_hits:
        return parsed

    effective_policy = (actor_policy
                        if actor_policy is not None else resolve_actor_policy())

    if role_email_hits and not effective_policy.can_mutate_remote:
        src, bad_email = role_email_hits[0]
        raise AuthError(
            f"Blocked role-agent {src} override {bad_email!r} under restricted "
            f"actor policy {effective_policy.actor_kind.value!r}.",
            error_code=ERROR_CODE_POLICY_DENIED,
            remediation=(
                "Use your own human email instead of a role-agent identity."),
            details={
                "email_source": src,
                "user_email_override": bad_email,
                "blocked_overrides": [f"{s}={v}" for s, v in role_email_hits],
                "actor_kind": effective_policy.actor_kind.value,
            },
        )

    if not is_push:
        return parsed

    if parsed.has_prohibited_push_mode:
        detail = "; ".join(parsed.prohibited_push_reasons)
        raise ExecutionError(
            f"Blocked prohibited 'git push' invocation for "
            f"{parsed.repo_identity_path!r}: {detail}",
            error_code=ERROR_CODE_GIT_POLICY_DENIED,
            remediation=(
                "Push explicit '<src>:refs/for/<branch>' refspecs without "
                "deletions, negative refspecs, wildcards, or '--all'/'--mirror'."
            ),
            details={
                "repo_identity_path": parsed.repo_identity_path,
                "reasons": list(parsed.prohibited_push_reasons),
            },
        )

    opt_policy = push_option_policy or DEFAULT_PUSH_OPTION_POLICY
    decision = opt_policy.evaluate_invocation(parsed, effective_policy)
    if not decision.allowed:
        detail = "; ".join(decision.reasons)
        raise AuthError(
            f"Blocked disallowed Gerrit push option(s) under actor policy "
            f"{effective_policy.actor_kind.value!r}: {detail}",
            error_code=ERROR_CODE_PUSH_OPTION_DENIED,
            remediation=(
                "Remove blocked push options (such as 'submit', 'm=', "
                "'publish-comments', 'ready', 'attention=', 'notify=ALL', or "
                "restricted labels) before pushing."),
            details={
                "rejected_options": list(decision.rejected_options),
                "reasons": list(decision.reasons),
                "actor_kind": effective_policy.actor_kind.value,
                "can_mutate_remote": effective_policy.can_mutate_remote,
                "repo_identity_path": parsed.repo_identity_path,
            },
        )

    if pre_push_hook is not None and not parsed.is_dry_run:
        if hook_state is not None:
            if getattr(hook_state, "in_push_hook", False):
                raise ExecutionError(
                    "Re-entrant 'git push' inside pre_push_hook is blocked.",
                    error_code=ERROR_CODE_GIT_POLICY_DENIED,
                    remediation=(
                        "Hooks may inspect git state, not trigger pushes."),
                )
            hook_state.in_push_hook = True
            try:
                pre_push_hook(parsed, effective_policy, cwd=cwd)
            finally:
                hook_state.in_push_hook = False
        else:
            pre_push_hook(parsed, effective_policy, cwd=cwd)
    return parsed
