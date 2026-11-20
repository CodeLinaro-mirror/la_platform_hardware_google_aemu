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

"""HTTP security tests for the standalone AEMU harness AuxPane sidecar (`aemu_harness_ui/server.py`)."""

from __future__ import annotations

import http.client
import importlib.util
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from types import ModuleType
import unittest
from unittest import mock
import urllib.error
import urllib.request

SIDECAR_SERVER = (
    Path(__file__).resolve().parents[1] / "harness" / "plugin" / "sidecars" / "aemu_harness_ui" / "server.py"
)
TOKEN = "harness-sidecar-test-token"
VALID_COMMIT = (
    "fix(harness): Fail closed on tokens\n\nExplain why: 测试_🚀_é.\n\n"
    "Bug: 485291270\nTest: python3 -m unittest discover -s tests -p '*_test.py'\n"
)


def _load_sidecar() -> ModuleType:
    spec = importlib.util.spec_from_file_location("aemu_harness_sidecar_security_test", SIDECAR_SERVER)
    assert spec is not None and spec.loader is not None, f"cannot load {SIDECAR_SERVER}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HarnessSidecarSecurityTest(unittest.TestCase):

    def setUp(self) -> None:
        self.module = _load_sidecar()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="harness_sidecar_security_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {
                "EMU_DEV_CLI_HARNESS_DIR": str(self.temp_dir / "harness"),
                "EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(self.temp_dir / "state"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def serve(self, ui_token: str) -> str:
        patcher = mock.patch.object(self.module, "UI_TOKEN", ui_token)
        patcher.start()
        self.addCleanup(patcher.stop)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.module.HarnessSidecarHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def request(
        self, url: str, token: str | None = None, body: bytes | None = None, content_type: str | None = "application/json"
    ) -> tuple[int, dict]:
        headers = {"X-Sidecar-Token": token} if token is not None else {}
        if body is not None and content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def validate(self, base: str, token: str | None, content_type: str | None = "application/json") -> int:
        body = json.dumps({"message": VALID_COMMIT}, ensure_ascii=False).encode("utf-8")
        return self.request(f"{base}/api/commit/validate", token, body, content_type)[0]

    def test_unset_token_fails_closed(self) -> None:
        base = self.serve("")
        status, payload = self.request(f"{base}/api/state?token=", "")
        self.assertEqual(status, 401)
        self.assertIn("no UI token configured", payload["error"])
        self.assertIn("ANTIGRAVITY_SIDECAR_UI_TOKEN", payload["error"])
        self.assertEqual(self.request(f"{base}/api/state?token=anything", "anything")[0], 401)
        self.assertEqual(self.validate(base, ""), 401)

    def test_requires_matching_token(self) -> None:
        base = self.serve(TOKEN)
        for token in (None, "", "wrong", TOKEN + "x", "tökén"):
            with self.subTest(token=token):
                self.assertEqual(self.request(f"{base}/api/state", token)[0], 401)
                self.assertEqual(self.validate(base, token), 401)
        self.assertEqual(self.request(f"{base}/api/state", TOKEN)[0], 200)
        self.assertEqual(self.request(f"{base}/api/state?conversationId=c1&token={TOKEN}")[0], 200)
        status, payload = self.request(
            f"{base}/api/commit/validate", TOKEN, json.dumps({"message": VALID_COMMIT}, ensure_ascii=False).encode("utf-8")
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["valid"], payload)

    def test_uses_constant_time_comparison(self) -> None:
        base = self.serve(TOKEN)
        hmac_module = self.module.web_security.hmac
        with mock.patch.object(hmac_module, "compare_digest", wraps=hmac_module.compare_digest) as compare_digest:
            self.assertEqual(self.request(f"{base}/api/state", TOKEN)[0], 200)
        compare_digest.assert_called_with(TOKEN.encode("utf-8"), TOKEN.encode("utf-8"))

    def test_post_requires_json_content_type(self) -> None:
        base = self.serve(TOKEN)
        for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
            with self.subTest(content_type=content_type):
                self.assertEqual(self.validate(base, TOKEN, content_type), 415)
        with mock.patch.object(self.module.subprocess, "run") as run:
            status, _ = self.request(
                f"{base}/api/workflow/approve", TOKEN, b'{"state_id": "s1"}', content_type="text/plain"
            )
        self.assertEqual(status, 415)
        run.assert_not_called()

    def test_post_rejects_malformed_and_oversized_bodies(self) -> None:
        base = self.serve(TOKEN)
        for body in (b"not json", b"[]", b"", b"\xff\xfe{}"):
            with self.subTest(body=body):
                self.assertEqual(self.request(f"{base}/api/commit/validate", TOKEN, body)[0], 400)
        conn = http.client.HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=5)
        try:
            conn.putrequest("POST", "/api/commit/validate")
            conn.putheader("X-Sidecar-Token", TOKEN)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(self.module.web_security.MAX_JSON_BODY_BYTES + 1))
            conn.endheaders(b"{}")
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()

    def test_workflow_approve_returns_500_when_cli_fails_and_200_on_success(self) -> None:
        base = self.serve(TOKEN)
        fail_proc = mock.MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: workflow state 'state_测试_🚀_é' not found\n",
        )
        with mock.patch.object(self.module.subprocess, "run", return_value=fail_proc):
            status, payload = self.request(
                f"{base}/api/workflow/approve",
                TOKEN,
                json.dumps({"state_id": "state_测试_🚀_é"}, ensure_ascii=False).encode("utf-8"),
            )
        self.assertEqual(status, 500)
        self.assertIn("state_测试_🚀_é", payload["error"])
        self.assertEqual(payload["exit_code"], 1)

        ok_proc = mock.MagicMock(returncode=0, stdout="Approved\n", stderr="")
        with mock.patch.object(self.module.subprocess, "run", return_value=ok_proc):
            status_ok, payload_ok = self.request(
                f"{base}/api/workflow/approve",
                TOKEN,
                json.dumps({"state_id": "state_测试_🚀_é"}, ensure_ascii=False).encode("utf-8"),
            )
        self.assertEqual(status_ok, 200)
        self.assertEqual(payload_ok["status"], "approved")

    def test_root_json_flag_is_not_shadowed_by_harness_subparser(self) -> None:
        import argparse
        from commands import harness

        root_parser = argparse.ArgumentParser()
        root_parser.add_argument("--json", action="store_true")
        subparsers = root_parser.add_subparsers(dest="subcommand")
        harness.register_parser(subparsers)

        parsed = root_parser.parse_args(["--json", "harness", "status"])
        self.assertTrue(parsed.json)


class HarnessSidecarInstallTest(unittest.TestCase):

    def test_installed_sidecar_loads_its_copy_of_web_security(self) -> None:
        from commands.harness.plugin_installer import (
            SIDECAR_WEB_SECURITY_RELPATH,
            get_harness_plugin_status,
            install_harness_plugin,
        )

        shared = Path(__file__).resolve().parents[1] / "src" / "core" / "web" / "security.py"
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "aemu-harness_测试"
            report = install_harness_plugin(
                target_dir=plugin_dir, source_plugin_dir=SIDECAR_SERVER.parents[2], cli_command="emu-dev-cli"
            )
            self.assertTrue(report["installed"], msg=str(report))
            installed_copy = plugin_dir / SIDECAR_WEB_SECURITY_RELPATH
            self.assertEqual(installed_copy.read_bytes(), shared.read_bytes())
            self.assertEqual(get_harness_plugin_status(target_dir=plugin_dir)["missing_files"], [])

            spec = importlib.util.spec_from_file_location(
                "aemu_harness_sidecar_installed_test", installed_copy.with_name("server.py")
            )
            module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            spec.loader.exec_module(module)  # type: ignore[union-attr]
            self.assertEqual(Path(module.web_security.__file__), installed_copy.resolve())


class HarnessSidecarWorkflowSessionTest(unittest.TestCase):
    """Covers sidecar `src/` bootstrap rollback and workflow view-model projection."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="harness_sidecar_wf_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)

    def _load_isolated_sidecar(self, name: str) -> ModuleType:
        import sys

        before = dict(sys.modules)

        def _restore_sys_modules() -> None:
            for mod_name in set(sys.modules) - set(before):
                sys.modules.pop(mod_name, None)
            sys.modules.update(before)

        self.addCleanup(_restore_sys_modules)
        spec = importlib.util.spec_from_file_location(name, SIDECAR_SERVER)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_sidecar_bootstrap_is_idempotent_zero_sys_path_and_skips_nonexistent_yaml(
        self,
    ) -> None:
        import subprocess
        import sys
        import textwrap

        repo_root = Path(__file__).resolve().parents[1]
        code = textwrap.dedent(
            f"""\
            import importlib.util, json, sys
            from pathlib import Path

            sys_path_before = list(sys.path)
            for idx in range(2):
                mod_name = f"sidecar_probe_{{idx}}"
                spec = importlib.util.spec_from_file_location(mod_name, {str(SIDECAR_SERVER)!r})
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
            sys_path_after = list(sys.path)

            src_dir = Path({str(repo_root / "src")!r})
            print(json.dumps({{
                "sys_path_unchanged": sys_path_before == sys_path_after,
                "has_core": "core" in sys.modules,
                "has_clients": "clients" in sys.modules,
                "has_lib": "lib" in sys.modules,
                "has_exec_lease": "lib.workflow_execution_lease" in sys.modules,
                "has_src_yaml": (src_dir / "yaml").exists(),
            }}))
            """
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout.strip())
        self.assertTrue(payload["sys_path_unchanged"])
        self.assertTrue(payload["has_core"])
        self.assertTrue(payload["has_clients"])
        self.assertTrue(payload["has_lib"])
        self.assertFalse(payload["has_exec_lease"])
        self.assertFalse(payload["has_src_yaml"])

    def test_sidecar_bootstrap_rolls_back_packages_and_child_submodules_on_failure(
        self,
    ) -> None:
        import sys

        mod = self._load_isolated_sidecar("sidecar_rollback_test")

        fake_src = self.temp_dir / "fake_src"
        (fake_src / "pkg_a").mkdir(parents=True)
        (fake_src / "pkg_a" / "__init__.py").write_text("OK = 1\n", encoding="utf-8")
        (fake_src / "pkg_b").mkdir(parents=True)
        (fake_src / "pkg_b" / "child.py").write_text("VAL = 2\n", encoding="utf-8")
        (fake_src / "pkg_b" / "__init__.py").write_text(
            "from . import child\nraise RuntimeError('boom during pkg_b')\n",
            encoding="utf-8",
        )

        with mock.patch.object(mod, "_SRC_BOOTSTRAP_PACKAGES", ("pkg_a", "pkg_b")):
            with self.assertRaisesRegex(RuntimeError, "boom during pkg_b"):
                mod._bootstrap_src_packages(fake_src)
        self.assertNotIn("pkg_a", sys.modules)
        self.assertNotIn("pkg_b", sys.modules)
        self.assertNotIn("pkg_b.child", sys.modules)

    def test_sidecar_list_workflow_sessions_projects_view_model_and_skips_corrupt_utf8(
        self,
    ) -> None:
        from workflows.core.state_store import WorkflowState, WorkflowStateStore

        store = WorkflowStateStore(self.temp_dir)
        store.save_session_state(
            "ui1",
            WorkflowState(
                state="WAITING_HUMAN",
                step=0,
                retries=2,
                metadata={"conversation_id": "conv-ui"},
            ),
            workflow_name="demo-wf",
        )
        corrupt = self.temp_dir / "demo-wf" / "STATE-corrupt.yaml"
        corrupt.write_bytes(b"\xff\xfe\x00corrupt")

        mod = self._load_isolated_sidecar("sidecar_ui_fields")

        with mock.patch.dict(
            os.environ,
            {"EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(self.temp_dir)},
            clear=False,
        ):
            sessions = mod.list_workflow_sessions(conversation_id="conv-ui")
        self.assertEqual(len(sessions), 1)
        expected_keys = {
            "workflow_name",
            "state_id",
            "state",
            "step",
            "retries",
            "stuck_reason",
            "conversation_id",
            "matches_conversation",
            "updated_at",
            "is_runner_active",
            "runner_lease_status",
            "is_display_active",
            "is_auto_resumable",
        }
        self.assertEqual(set(sessions[0].keys()), expected_keys)
        for internal_key in (
            "state_file",
            "created_at_ns",
            "yaml_mtime_ns",
            "yaml_size_bytes",
            "has_call_stack",
            "is_sub_workflow",
        ):
            self.assertNotIn(internal_key, sessions[0])
        self.assertEqual(sessions[0]["state"], "WAITING_HUMAN")
        self.assertEqual(sessions[0]["step"], 0)
        self.assertTrue(sessions[0]["matches_conversation"])
        self.assertTrue(sessions[0]["is_display_active"])
        self.assertFalse(sessions[0]["is_auto_resumable"])


if __name__ == "__main__":
    unittest.main()
