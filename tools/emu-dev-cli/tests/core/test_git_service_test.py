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

"""Hermetic unit tests for core.git and clients.git_service (GitService, ProdGitService, FakeGitService)."""

from pathlib import Path
import unittest

from clients.git_service import (
    FakeGitService,
    GitCommitInfo,
    GitService,
    PrePushHook,
    ProdGitService,
)
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
)
from core.context import ExecutionContext
from core.errors import AuthError, ExecutionError, SubprocessError
from core.process import FakeProcessRunner, ProcessResult


class GitServiceTest(unittest.TestCase):
    """Tests ProdGitService over FakeProcessRunner and FakeGitService in-memory semantics."""

    def test_execution_context_resolves_fake_git_service(self) -> None:
        ctx = ExecutionContext.for_testing()
        self.assertIsInstance(ctx.git_service, GitService)
        self.assertIs(ctx.git_service, ctx.fake_git_service)

    def test_prod_git_service_delegates_to_process_runner(self) -> None:
        runner = FakeProcessRunner()
        runner.register_prefix(
            ["git", "rev-parse", "--show-toplevel"],
            ProcessResult(
                args=("git", "rev-parse", "--show-toplevel"),
                returncode=0,
                stdout="/tmp/repo_测试\n",
            ),
        )
        runner.register_prefix(
            ["git", "status", "--porcelain"],
            ProcessResult(
                args=("git", "status", "--porcelain"),
                returncode=0,
                stdout="",
            ),
        )
        git = ProdGitService(runner, default_cwd="/tmp/repo_测试")
        self.assertEqual(git.top_level(), Path("/tmp/repo_测试").resolve())
        self.assertTrue(git.is_clean())

    def test_fake_git_service_commit_lifecycle_and_ancestry(self) -> None:
        git = FakeGitService(repo_root=Path("/tmp/fake_repo"))
        self.assertTrue(git.is_git_repo())
        self.assertEqual(git.top_level(), Path("/tmp/fake_repo").resolve())

        base = git.seed_commit(
            "1111111111111111111111111111111111111111",
            "feat(core): Initial commit\n\nBug: 123\nChange-Id: I1111111111111111111111111111111111111111",
        )
        self.assertEqual(git.head_sha(), base.sha)
        self.assertEqual(git.commit_subject(), "feat(core): Initial commit")

        git.set_dirty(" M src/a.py\n?? untracked.txt\n")
        self.assertFalse(git.is_clean(untracked=True))
        self.assertFalse(git.is_clean(untracked=False))

        git.add(["src/a.py"])
        git.commit(
            "fix(core): Address issue 测试_🚀\n\nBug: 456\nChange-Id: I2222222222222222222222222222222222222222"
        )
        self.assertTrue(git.is_clean())
        head_sha = git.head_sha()
        self.assertNotEqual(head_sha, base.sha)
        self.assertEqual(git.commit_parents("HEAD"), [base.sha])
        self.assertTrue(git.is_ancestor(base.sha, head_sha))
        self.assertEqual(git.diff_names("HEAD~1", "HEAD"), ["src/a.py"])
        self.assertEqual(
            git.find_commit_by_grep("I2222222222222222222222222222222222222222"),
            head_sha,
        )

        git.set_config("push.negotiate", "false")
        self.assertEqual(git.get_config("push.negotiate"), "false")

        with self.assertRaises(SubprocessError):
            git.rev_parse("nonexistent_ref", check=True)

    def test_rebase_merge_tree_branch_and_push_gerrit(self) -> None:
        git = FakeGitService(current_branch_name="feat-branch")
        self.assertEqual(git.current_branch(), "feat-branch")
        git.current_branch_name = "HEAD"
        self.assertEqual(git.current_branch(), "")

        base = git.seed_commit("base1", "chore: Base\n")
        up = git.seed_commit(
            "up1",
            "feat: Upstream\n",
            parents=(base.sha,),
            changed_files=("src/up_测试.py",),
        )
        local = git.seed_commit(
            "loc1",
            "feat: Local\n",
            parents=(base.sha,),
            changed_files=("src/loc.py",),
        )

        self.assertEqual(git.log_oneline("base1..up1"), ["up1 feat: Upstream"])
        self.assertEqual(git.diff_names("base1", "up1"), ["src/up_测试.py"])

        # Clean merge_tree_check and rebase_onto
        merge_ok = git.merge_tree_check("up1", "loc1", merge_base="base1")
        self.assertEqual(merge_ok.returncode, 0)
        rebase_ok = git.rebase_onto("up1", "base1", "loc1")
        self.assertEqual(rebase_ok.returncode, 0)
        self.assertEqual(git.commit_parents("HEAD"), [up.sha])

        # Rebasing a commit by SHA moves HEAD only; it must not turn the SHA into a branch.
        git.rebase_onto("up1", "base1", "loc1")
        self.assertEqual(git.rev_parse("loc1"), "loc1")
        branch_tip = git.seed_commit("feat_tip", "feat: Branch tip\n", parents=(base.sha,))
        git.refs["feat-branch"] = branch_tip.sha
        git.rebase_onto("up1", "base1", "feat-branch")
        self.assertNotEqual(git.rev_parse("feat-branch"), branch_tip.sha)
        self.assertEqual(git.current_branch(), "feat-branch")

        # Conflicting merge_tree_check and rebase_onto + abort_rebase
        git.merge_tree_conflicts.add(("up1", "loc1"))
        merge_conflict = git.merge_tree_check("up1", "loc1", merge_base="base1")
        self.assertEqual(merge_conflict.returncode, 1)
        rebase_conflict = git.rebase_onto("up1", "base1", "loc1")
        self.assertEqual(rebase_conflict.returncode, 1)
        self.assertFalse(git.is_clean())
        git.abort_rebase()
        self.assertTrue(git.is_clean())

        # checkout_branch and push_gerrit
        git.checkout_branch("synced-branch", local.sha, force=True)
        self.assertEqual(git.current_branch(), "synced-branch")
        push_res = git.push_gerrit(
            "aosp",
            local.sha,
            "studio-main",
            topic="my-topic",
            notify="OWNER",
            presubmit_ready=True,
            extra_options=("wip",),
        )
        self.assertEqual(push_res.returncode, 0)
        self.assertEqual(
            git.pushed_refs[-1],
            (
                "aosp",
                "loc1:refs/for/studio-main",
                ("notify=OWNER", "nokeycheck", "topic=my-topic", "l=Presubmit-Ready+1", "wip"),
            ),
        )

    def test_prod_git_service_blocks_prohibited_plumbing_and_unsafe_configs(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        git = ProdGitService(runner, default_cwd="/tmp/repo", actor_policy=auto)
        self.assertIs(git.actor_policy, auto)
        self.assertIsNone(git.pre_push_hook)

        for subcmd in ("send-pack", "http-push", "receive-pack", "daemon"):
            with self.assertRaises(ExecutionError) as cm:
                git.run_git([subcmd, "goog"])
            self.assertEqual(cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED)

        for unsafe_args in (
            ["-c", "http.extraheader=Authorization: secret", "status"],
            ["-c", "core.sshCommand=evil", "fetch"],
            ["-c", "core.pager=less", "log"],
            ["--config-env=core.pager=PAGER_VAR", "status"],
            ["--exec-path=/tmp/evil", "status"],
            ["push", "--receive-pack=evil", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--exec=evil", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--dry-run", "--exec=evil", "goog", "HEAD:refs/for/studio-main"],
        ):
            with self.assertRaises(ExecutionError) as cm:
                git.run_git(unsafe_args)
            self.assertEqual(cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED)

        with self.assertRaises(ExecutionError):
            git.run_git(["status"], env={"GIT_SSH_COMMAND": "evil"})
        with self.assertRaises(ExecutionError):
            git.run_git(["status"], env={"GIT_CONFIG_KEY_0": "push.pushoption"})

        # No subprocesses may have executed for any rejected call.
        self.assertEqual(runner.calls, [])

    def test_prod_git_service_blocks_role_email_spoof_for_restricted_actor(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        git = ProdGitService(runner, default_cwd="/tmp/repo", actor_policy=human)

        with self.assertRaises(AuthError) as cm:
            git.run_git([
                "-c", "user.email=groupagent-emu@google.com", "commit", "-m", "hi"
            ])
        self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        self.assertEqual(runner.calls, [])

        # Human email is allowed for restricted actor.
        runner.queue_response(returncode=0, stdout="")
        res = git.run_git(["-c", "user.email=alice@google.com", "status"])
        self.assertEqual(res.returncode, 0)

        # Role email is allowed for autonomous agent.
        auto_runner = FakeProcessRunner()
        auto_runner.queue_response(returncode=0, stdout="")
        auto_git = ProdGitService(
            auto_runner,
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT),
        )
        res_auto = auto_git.run_git([
            "-c", "user.email=groupagent-emu@google.com", "status"
        ])
        self.assertEqual(res_auto.returncode, 0)

    def test_prod_git_service_push_option_policy_and_prohibited_modes(
        self,
    ) -> None:
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        runner = FakeProcessRunner()
        git_human = ProdGitService(runner, default_cwd="/tmp/repo", actor_policy=human)

        # Prohibited push modes & refspecs blocked regardless of actor.
        for bad_push in (
            ["push", "goog"],
            ["push", "--all", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--mirror", "goog"],
            ["push", "-d", "goog", "HEAD:refs/for/studio-main"],
            ["push", "goog", ":refs/heads/studio-main"],
            ["push", "goog", "^HEAD:refs/for/studio-main"],
            ["push", "goog", "studio-main"],
            ["push", "goog", "HEAD:refs/heads/studio-main"],
        ):
            with self.assertRaises(ExecutionError):
                git_human.run_git(bad_push)
        self.assertEqual(runner.calls, [])

        # Allowed options under restricted (human) policy.
        for ok_push in (
            [
                "push", "goog", "HEAD:refs/for/studio-main",
                "-o", "wip", "-o", "private", "-o", "remove-private",
                "-o", "nokeycheck", "-o", "topic=my-topic",
                "-o", "hashtag=t1", "-o", "ht=t2",
                "-o", "r=alice@google.com", "-o", "cc=bob@google.com",
                "-o", "notify=NONE", "-o", "notify=OWNER",
                "-o", "l=Presubmit-Ready+1", "-o", "label=Presubmit-Ready+1",
            ],
            ["push", "goog", "HEAD:refs/for/studio-main%wip,topic=x,notify=OWNER"],
            ["-c", "push.pushoption=nokeycheck", "push", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--help"],
        ):
            runner.queue_response(returncode=0, stdout="ok")
            self.assertEqual(git_human.run_git(ok_push).returncode, 0)

        # Disallowed options across -o, -c push.pushoption, GIT_CONFIG_*, and %suffix.
        pre_count = len(runner.calls)
        for bad_opt in (
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "m=reply"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "message=reply"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "l=Code-Review+2"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "label=Verified+1"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "submit"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "publish-comments"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "ready"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "attention=alice"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "a=alice"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "notify=ALL"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "notify=OWNER_REVIEWERS"],
            ["push", "goog", "HEAD:refs/for/studio-main%wip,publish-comments"],
            ["-c", "push.pushoption=ready", "push", "goog", "HEAD:refs/for/studio-main"],
        ):
            with self.assertRaises(AuthError) as cm:
                git_human.run_git(bad_opt)
            self.assertEqual(cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)
        with self.assertRaises(AuthError):
            git_human.run_git(
                ["push", "goog", "HEAD:refs/for/studio-main"],
                env={
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "push.pushoption",
                    "GIT_CONFIG_VALUE_0": "ready",
                },
            )
        self.assertEqual(len(runner.calls), pre_count)

        # Autonomous agent permits review replies/notify=ALL, still blocks submit.
        auto_runner = FakeProcessRunner()
        git_auto = ProdGitService(auto_runner, actor_policy=auto)
        auto_runner.queue_response(returncode=0, stdout="ok")
        res = git_auto.run_git([
            "push", "goog", "HEAD:refs/for/studio-main%ready,m=done,notify=ALL"
        ])
        self.assertEqual(res.returncode, 0)
        with self.assertRaises(AuthError):
            git_auto.run_git(
                ["push", "goog", "HEAD:refs/for/studio-main", "-o", "submit"]
            )

    def test_prod_git_service_single_fire_pre_push_hook_and_dry_run_exempt(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        events: list[tuple[str, str]] = []
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)

        def _hook(inv, pol, *, cwd=None) -> None:
            del cwd
            # Allowed to run read-only git inspection during hook.
            git_svc.run_git(["rev-parse", "HEAD"])
            events.append((inv.repo_identity_path, pol.actor_kind.value))

        self.assertIsInstance(_hook, PrePushHook)
        git_svc = ProdGitService(
            runner,
            default_cwd="/tmp/worktree",
            actor_policy=human,
            pre_push_hook=_hook,
        )
        self.assertIs(git_svc.pre_push_hook, _hook)

        # push_gerrit -> run_git must fire pre_push_hook EXACTLY ONCE.
        runner.queue_response(returncode=0, stdout="abc123\n")  # rev-parse
        runner.queue_response(returncode=0, stdout="pushed\n")  # push
        res = git_svc.push_gerrit(
            "goog", "HEAD", "studio-main", topic="stack", presubmit_ready=True
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(events, [("/tmp/worktree", "human_interactive")])

        # -n / --dry-run pushes are exempt from pre_push_hook.
        runner.queue_response(returncode=0, stdout="dry-run\n")
        git_svc.run_git(["push", "-n", "goog", "HEAD:refs/for/studio-main"])
        runner.queue_response(returncode=0, stdout="dry-run\n")
        git_svc.run_git(["push", "--dry-run", "goog", "HEAD:refs/for/studio-main"])
        self.assertEqual(len(events), 1)

        # Re-entrant git push inside pre_push_hook fails closed.
        re_runner = FakeProcessRunner()

        def _reentrant(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            re_git.run_git(["push", "goog", "HEAD:refs/for/studio-main"])

        re_git = ProdGitService(
            re_runner, actor_policy=human, pre_push_hook=_reentrant
        )
        with self.assertRaisesRegex(ExecutionError, "Re-entrant"):
            re_git.run_git(["push", "goog", "HEAD:refs/for/studio-main"])
        self.assertEqual(re_runner.calls, [])

        # Hook aborting blocks subprocess execution.
        abort_runner = FakeProcessRunner()

        def _abort(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            raise ExecutionError("missing proof receipt")

        abort_git = ProdGitService(
            abort_runner, actor_policy=human, pre_push_hook=_abort
        )
        with self.assertRaisesRegex(ExecutionError, "missing proof receipt"):
            abort_git.run_git(["push", "goog", "HEAD:refs/for/studio-main"])
        self.assertEqual(abort_runner.calls, [])

        # Direct call to `enforce_git_invocation_policy` without `hook_state`.
        from core.git_policy_guard import enforce_git_invocation_policy

        direct_hits: list[str] = []
        enforce_git_invocation_policy(
            ["push", "goog", "HEAD:refs/for/studio-main"],
            cwd="/tmp/direct",
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: direct_hits.append(
                f"{inv.subcommand}:{cwd}:{pol.actor_kind.value}"
            ),
        )
        self.assertEqual(
            direct_hits, ["push:/tmp/direct:human_interactive"]
        )

    def test_ambient_env_git_overrides_and_unrelated_case_fold_filtering(
        self,
    ) -> None:
        import os
        from unittest.mock import patch

        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        git_svc = ProdGitService(runner, actor_policy=human)

        # Unrelated case-folded keys (`http_proxy`/`HTTP_PROXY`) MUST NOT fail.
        runner.queue_response(returncode=0, stdout="ok\n")
        res = git_svc.run_git(
            ["status"],
            env={
                "http_proxy": "http://proxy.example:8080",
                "HTTP_PROXY": "http://proxy.example:8080",
            },
        )
        self.assertEqual(res.returncode, 0)

        # Case-folded `GIT_*` duplicate keys MUST still fail closed.
        with self.assertRaises(ExecutionError):
            git_svc.run_git(
                ["status"],
                env={"git_dir": "/tmp/a", "GIT_DIR": "/tmp/b"},
            )

        # Ambient `os.environ` unsafe `GIT_*` override is caught when env=None.
        with patch.dict(
            os.environ, {"GIT_SSH_COMMAND": "sh -c pwned"}, clear=False
        ):
            with self.assertRaises(ExecutionError):
                git_svc.run_git(["status"])

        with patch.dict(
            os.environ, {"GIT_EDITOR": "sh -c evil"}, clear=False
        ):
            with self.assertRaises(ExecutionError):
                git_svc.run_git(["status"])

        # Ambient non-executing `GIT_EDITOR=false` + `GIT_PAGER=cat` pass cleanly.
        runner.queue_response(returncode=0, stdout="clean\n")
        with patch.dict(
            os.environ,
            {"GIT_EDITOR": "false", "GIT_PAGER": "cat"},
            clear=False,
        ):
            self.assertEqual(git_svc.run_git(["status"]).returncode, 0)

        # Explicit `env={"GIT_EDITOR": "false"}` stays strictly blocked.
        with self.assertRaises(ExecutionError):
            git_svc.run_git(["status"], env={"GIT_EDITOR": "false"})

    def test_role_agent_email_anti_spoofing_variants_env_config_and_commit(
        self,
    ) -> None:
        import os
        from unittest.mock import patch

        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        git_human = ProdGitService(runner, actor_policy=human)
        git_auto = ProdGitService(runner, actor_policy=auto)

        overlong = f"groupagent-{'x' * 200}@google.com"
        for spoof_args in (
            ["-c", "user.email=groupagent-bot+tag@google.com", "status"],
            ["-c", "user.email=Bot <groupagent-bot@google.com>", "status"],
            ["-c", "user.email=<corpagent-eng-bot@google.com", "status"],
            ["-c", f"user.email={overlong}", "status"],
            [
                "-c",
                "user.email=groupagent-bot@google.com",
                "-c",
                "user.email=alice@google.com",
                "status",
            ],
            ["config", "user.email", "groupagent-bot+x@google.com"],
            ["config", "--global", "user.email", "corpagent-eng-a@google.com"],
            ["commit", "--author=Bot <groupagent-bot@google.com>", "-m", "hi"],
            ["commit", "--author", "corpagent-foo+1@google.com", "-m", "hi"],
        ):
            with self.assertRaises(AuthError, msg=str(spoof_args)):
                git_human.run_git(spoof_args, env={})

        for env_key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL", "EMAIL"):
            with self.assertRaises(AuthError, msg=env_key):
                git_human.run_git(
                    ["status"],
                    env={env_key: "groupagent-bot+tag@google.com"},
                )
            with patch.dict(
                os.environ,
                {env_key: "Bot <corpagent-eng-x@google.com>"},
                clear=False,
            ):
                with self.assertRaises(AuthError, msg=f"ambient:{env_key}"):
                    git_human.run_git(["status"])

        # Legitimate human email, config unset, and autonomous agent pass cleanly.
        runner.queue_response(returncode=0, stdout="ok\n")
        git_human.run_git(
            ["-c", "user.email=alice+groupagent-test@google.com", "status"],
            env={},
        )
        runner.queue_response(returncode=0, stdout="ok\n")
        git_human.run_git(["config", "--unset", "user.email"], env={})
        runner.queue_response(returncode=0, stdout="ok\n")
        git_auto.run_git(
            ["config", "user.email", "groupagent-bot@google.com"], env={}
        )

    def test_lazy_actor_policy_and_custom_push_option_policy(self) -> None:
        from unittest.mock import patch
        from core.git_argv import PushOptionPolicy

        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        lazy_git = ProdGitService(runner)
        self.assertIsNone(lazy_git.actor_policy)
        with patch(
            "core.git_policy_guard.resolve_actor_policy", return_value=human
        ):
            with self.assertRaises(AuthError):
                lazy_git.run_git(
                    ["push", "goog", "HEAD:refs/for/studio-main", "-o", "ready"],
                    env={},
                )
        self.assertEqual(runner.calls, [])

        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        permissive_submit = PushOptionPolicy(block_submit_for_autonomous=False)
        auto_git = ProdGitService(
            runner,
            actor_policy=auto,
            push_option_policy=permissive_submit,
        )
        runner.queue_response(returncode=0, stdout="ok\n")
        res = auto_git.run_git(
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "submit"],
            env={},
        )
        self.assertEqual(res.returncode, 0)

    def test_abbreviated_commit_author_and_config_email_writes_blocked(
            self) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        git_svc = ProdGitService(runner, actor_policy=human)
        for bad_args in (
            ["commit", "--aut=Bot <groupagent-bot@google.com>", "-m", "msg"],
            ["commit", "--au", "groupagent-bot@google.com", "-m", "msg"],
            ["commit", "-m", "hi", "--autho=role <groupagent-x@google.com>"],
            ["config", "-f", "/tmp/c", "user.email", "groupagent-x@google.com"],
            ["config", "--file", "/tmp/c", "set", "user.email", "groupagent-x@google.com"],
            ["config", "set", "--type", "string", "user.email", "groupagent-x@google.com"],
            ["config", "author.email", "groupagent-x@google.com"],
            ["config", "committer.email", "groupagent-x@google.com"],
            ["-c", "author.email=groupagent-x@google.com", "status"],
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises((AuthError, ExecutionError)):
                    git_svc.run_git(bad_args, env={})
        # Read-only/unset config subcommands & human commit `-m --author` pass.
        for ok_args in (
            ["config", "get", "user.email"],
            ["config", "unset", "author.email"],
            ["config", "--get", "user.email", "groupagent-x@google.com"],
            ["commit", "-m", "--author=groupagent-x@google.com"],
        ):
            runner.queue_response(returncode=0, stdout="ok\n")
            res = git_svc.run_git(ok_args, env={})
            self.assertEqual(res.returncode, 0)


if __name__ == "__main__":
    unittest.main()
