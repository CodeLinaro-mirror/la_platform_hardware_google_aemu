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
"""Isolated loader contract, startup-import, and fresh-load tests for P1."""

from __future__ import annotations

import ast
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest

from commands.harness.plugin_installer import (
    get_default_plugin_dest_dir,
    get_harness_plugin_status,
    install_harness_plugin,
)
from install.installer import _load_fresh_plugin_installer_module
from testlib.plugin_bundle_fixtures import (
    build_plugin_source_tree,
    build_release_layout,
    build_standard_reconciliation_fixture,
    diff_snapshots,
    snapshot_tree,
)

REPO_TOOL_ROOT: Path = Path(__file__).resolve().parents[1]
SRC_ROOT: Path = REPO_TOOL_ROOT / "src"
MAIN_PY_PATH: Path = SRC_ROOT / "__main__.py"
PLUGIN_INSTALLER_PY: Path = (SRC_ROOT / "commands" / "harness" /
                             "plugin_installer.py")

# Exact literal `(module, name)` first-party import tables for
# `plugin_installer.py`. Any CL touching its imports updates these tables.
EXPECTED_MODULE_LEVEL_FIRST_PARTY_IMPORTS: frozenset[tuple[
    str, str]] = frozenset({
        ("commands.harness.constants", "PLUGIN_DIR_NAME"),
        ("commands.harness.goldfish_libs", "REUSABLE_LIBS_CATALOG"),
        ("commands.source_directory", "get_all_source_directories"),
        ("commands.source_directory", "get_source_directory"),
    })
EXPECTED_FUNCTION_LEVEL_FIRST_PARTY_IMPORTS: frozenset[tuple[
    str, str]] = frozenset({
        ("install", "plugin_bundle"),
    })


def _extract_main_startup_import_source(main_py: Path) -> str:
    """Extracts non-stdlib top-level imports from `src/__main__.py`."""
    raw = main_py.read_text(encoding="utf-8")
    tree = ast.parse(raw, filename=str(main_py))
    lines: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            if any(
                    a.name.split(".", 1)[0] not in sys.stdlib_module_names
                    for a in stmt.names):
                lines.append(ast.unparse(stmt))
        elif isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            if mod and mod.split(".", 1)[0] not in sys.stdlib_module_names:
                lines.append(ast.unparse(stmt))
    return "\n".join(lines)


def _run_child_python(script: str) -> subprocess.CompletedProcess[str]:
    """Executes `script` in an isolated interpreter without `PYTHONPATH`."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        [sys.executable, "-I", "-"],
        input=script,
        text=True,
        capture_output=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def _copy_minimal_tree(dst_root: Path) -> Path:
    """Copies `src/`, `workflows/`, and `harness/plugin/` into `dst_root`."""
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(SRC_ROOT, dst_root / "src", ignore=ignore)
    shutil.copytree(
        REPO_TOOL_ROOT / "workflows",
        dst_root / "workflows",
        ignore=ignore,
    )
    shutil.copytree(
        REPO_TOOL_ROOT / "harness" / "plugin",
        dst_root / "harness" / "plugin",
        ignore=ignore,
    )
    return dst_root


def _run_fresh_load_child(
    tree_a: Path,
    release_b: Path,
    dest: Path,
    startup_imports: str,
) -> dict[str, object]:
    """Starts child Python from `tree_a` and fresh-loads `release_b`."""
    indented_imports = textwrap.indent(startup_imports, "        ").lstrip()
    script = textwrap.dedent(f"""\
        import json
        import sys
        from pathlib import Path
        sys.path.insert(0, {str(tree_a / 'src')!r})
        sys.path.insert(0, {str(tree_a)!r})
        {indented_imports}
        loaded_before = [
            m for m in sys.modules
            if m == "install.plugin_bundle"
            or m.startswith("install.plugin_bundle_")
        ]
        assert not loaded_before, loaded_before
        tree_a_res = Path({str(tree_a)!r}).resolve()
        rel_b_res = Path({str(release_b)!r}).resolve()
        assert Path(installer.__file__).resolve().is_relative_to(tree_a_res)
        mod = installer._load_fresh_plugin_installer_module({str(release_b)!r})
        assert Path(mod.__file__).resolve().is_relative_to(rel_b_res)
        rep = mod.install_harness_plugin(
            target_dir={str(dest)!r},
            source_plugin_dir={str(release_b / 'lib' / 'harness' / 'plugin')!r},
            cli_command="emu-dev-cli",
            cli_src_dir={str(release_b / 'lib')!r},
        )
        bundle_files = {{
            m: getattr(sys.modules[m], "__file__", None)
            for m in sorted(sys.modules)
            if m == "install.plugin_bundle"
            or m.startswith("install.plugin_bundle_")
        }}
        print(json.dumps({{
            "installed": rep["installed"],
            "error": rep.get("error"),
            "installer_marker": rep.get("installer_marker"),
            "bundle_marker": rep.get("bundle_marker"),
            "bundle_files": bundle_files,
        }}))
    """)
    proc = _run_child_python(script)
    if proc.returncode != 0:
        raise AssertionError(f"Child failed (rc={proc.returncode}):\n"
                             f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


class StartupImportIsolationTest(unittest.TestCase):
    """Suite 18: Neither `plugin_bundle*` nor `pstack_bundle_sync` preloads."""

    def test_main_startup_imports_leave_plugin_bundle_absent(self) -> None:
        startup_imports = _extract_main_startup_import_source(MAIN_PY_PATH)
        self.assertIn("from install import installer", startup_imports)
        indented_imports = textwrap.indent(startup_imports,
                                           "            ").lstrip()
        script = textwrap.dedent(f"""\
            import json
            import sys
            sys.path.insert(0, {str(SRC_ROOT)!r})
            sys.path.insert(0, {str(REPO_TOOL_ROOT)!r})
            {indented_imports}
            bundle_mods = sorted(
                m for m in sys.modules
                if m == "install.plugin_bundle"
                or m.startswith("install.plugin_bundle_")
            )
            print(json.dumps({{
                "bundle_mods": bundle_mods,
                "has_pstack_bundle_sync": (
                    "install.pstack_bundle_sync" in sys.modules
                ),
                "has_installer": "install.installer" in sys.modules,
            }}))
        """)
        proc = _run_child_python(script)
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}",
        )
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data["has_installer"])
        self.assertEqual(data["bundle_mods"], [])
        self.assertFalse(data["has_pstack_bundle_sync"])


class FirstPartyImportTableAndInterfaceContractTest(unittest.TestCase):
    """Suite 19: Import table, no `@dataclass`, loader keywords & report."""

    def test_plugin_installer_import_table_and_no_dataclass(self) -> None:
        source = PLUGIN_INSTALLER_PY.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(PLUGIN_INSTALLER_PY))

        mod_level: set[tuple[str, str]] = set()
        func_level: set[tuple[str, str]] = set()

        def _record(node: ast.AST, target: set[tuple[str, str]]) -> None:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "*")
                    top = alias.name.split(".", 1)[0]
                    self.assertNotIn(top, {"importlib", "dataclasses"})
                    if top not in sys.stdlib_module_names:
                        target.add((alias.name, alias.asname or alias.name))
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level,
                    0,
                    msg=f"Relative import forbidden at line {node.lineno}",
                )
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                self.assertNotIn(top, {"importlib", "dataclasses"})
                for alias in node.names:
                    self.assertNotEqual(
                        alias.name,
                        "*",
                        msg=f"Star import in {mod}",
                    )
                    if mod and top not in sys.stdlib_module_names:
                        target.add((mod, alias.name))

        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                _record(stmt, mod_level)
            else:
                for sub in ast.walk(stmt):
                    if isinstance(sub, (ast.Import, ast.ImportFrom)):
                        _record(sub, func_level)

        self.assertEqual(mod_level, EXPECTED_MODULE_LEVEL_FIRST_PARTY_IMPORTS)
        self.assertEqual(
            func_level,
            EXPECTED_FUNCTION_LEVEL_FIRST_PARTY_IMPORTS,
        )
        self.assertNotIn(("install", "plugin_bundle"), mod_level)

        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, {"__import__", "dataclass"})
            if isinstance(node, ast.ClassDef):
                for dec in node.decorator_list:
                    self.assertNotIn("dataclass", ast.unparse(dec))

    def test_loader_keywords_defaults_and_mutable_report_contract(self) -> None:
        sig = inspect.signature(install_harness_plugin)
        for kw in (
                "target_dir",
                "source_plugin_dir",
                "cli_command",
                "cli_src_dir",
                "scope",
                "workspace_dir",
        ):
            self.assertIn(
                kw,
                sig.parameters,
                msg=f"Missing required loader keyword: {kw}",
            )
        for name, param in sig.parameters.items():
            self.assertIsNot(
                param.default,
                inspect.Parameter.empty,
                msg=f"install_harness_plugin param {name!r} must be optional",
            )

        dest_sig = inspect.signature(get_default_plugin_dest_dir)
        for name, param in dest_sig.parameters.items():
            self.assertIsNot(
                param.default,
                inspect.Parameter.empty,
                msg=(f"get_default_plugin_dest_dir param {name!r} "
                     f"must be optional"),
            )
        self.assertIsInstance(get_default_plugin_dest_dir(), Path)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_plugin_source_tree(base / "src_plugin")
            dest = base / "plugins" / "aemu-harness"

            ok_report = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=SRC_ROOT,
                scope="global",
                workspace_dir=None,
            )
            self.assertIs(type(ok_report), dict)
            for k in (
                    "installed",
                    "plugin_dir",
                    "cli_command",
                    "installed_files",
            ):
                self.assertIn(k, ok_report)
            ok_report["restarted_sidecar_pids"] = [1234]
            self.assertEqual(ok_report["restarted_sidecar_pids"], [1234])

            missing_src = base / "missing_src"
            missing_src.mkdir()
            fail_report = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=missing_src,
                cli_command="emu-dev-cli",
            )
            self.assertIs(type(fail_report), dict)
            self.assertFalse(fail_report["installed"])
            for k in (
                    "installed",
                    "plugin_dir",
                    "cli_command",
                    "installed_files",
                    "error",
            ):
                self.assertIn(k, fail_report)
            fail_report["restarted_sidecar_pids"] = []


class FreshLoadAndSameTreePairingTest(unittest.TestCase):
    """Suite 20: Release fresh-load, eviction, cold-install, and markers."""

    def test_release_fresh_load_evicts_mismatched_bundle_restores_path(
            self) -> None:
        import install.plugin_bundle as _checkout_pb  # noqa: F401

        install_pkg = sys.modules["install"]
        orig_path = list(install_pkg.__path__)
        saved_bundle_mods = {
            name: sys.modules[name]
            for name in list(sys.modules)
            if name == "install.plugin_bundle" or
            name.startswith("install.plugin_bundle_")
        }
        self.assertGreaterEqual(len(saved_bundle_mods), 2)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            release_dir = build_release_layout(REPO_TOOL_ROOT, base / "release")
            try:
                mod = _load_fresh_plugin_installer_module(str(release_dir))
                loaded_path = Path(mod.__file__).resolve()
                self.assertTrue(
                    loaded_path.is_relative_to(release_dir.resolve()),
                    msg=(f"Expected fresh load from {release_dir}, "
                         f"got fallback {loaded_path}"),
                )
                dest = base / "plugins" / "aemu-harness"
                rep = mod.install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=release_dir / "lib" / "harness" /
                    "plugin",
                    cli_command="emu-dev-cli",
                    cli_src_dir=release_dir / "lib",
                )
                self.assertTrue(rep["installed"], msg=str(rep))
                self.assertTrue((dest / "plugin.json").is_file())
                for full_name in saved_bundle_mods:
                    reloaded = sys.modules[full_name]
                    reloaded_path = Path(reloaded.__file__).resolve()
                    self.assertTrue(
                        reloaded_path.is_relative_to(release_dir.resolve()),
                        msg=(f"{full_name} was not evicted/reloaded from "
                             f"release_dir: {reloaded.__file__}"),
                    )
                self.assertEqual(list(install_pkg.__path__), orig_path)
            finally:
                for full_name, orig_mod in saved_bundle_mods.items():
                    sys.modules[full_name] = orig_mod
                    setattr(
                        install_pkg,
                        full_name.removeprefix("install."),
                        orig_mod,
                    )
                install_pkg.__path__[:] = orig_path

    def test_same_tree_marker_pairing_in_child_interpreter(self) -> None:
        startup_imports = _extract_main_startup_import_source(MAIN_PY_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tree_a = _copy_minimal_tree(base / "tree_a")
            tree_b = _copy_minimal_tree(base / "tree_b")

            for label, tree in (("TREE_A", tree_a), ("TREE_B", tree_b)):
                pb_path = tree / "src" / "install" / "plugin_bundle.py"
                pb_path.write_text(
                    pb_path.read_text(encoding="utf-8") +
                    f'\n_PAIRING_MARKER = "{label}_BUNDLE"\n',
                    encoding="utf-8",
                )
                pi_path = (tree / "src" / "commands" / "harness" /
                           "plugin_installer.py")
                pi_wrapper = (
                    "\n_orig_install_harness_plugin = install_harness_plugin\n"
                    "def install_harness_plugin(*args, **kwargs):\n"
                    "    rep = _orig_install_harness_plugin(*args, **kwargs)\n"
                    "    if rep.get('installed'):\n"
                    f"        rep['installer_marker'] = '{label}_INSTALLER'\n"
                    "        rep['bundle_marker'] = getattr(\n"
                    "            _load_plugin_bundle(),\n"
                    "            '_PAIRING_MARKER',\n"
                    "            None,\n"
                    "        )\n"
                    "    return rep\n")
                pi_path.write_text(
                    pi_path.read_text(encoding="utf-8") + pi_wrapper,
                    encoding="utf-8",
                )

            rel_b = build_release_layout(tree_b, base / "release_b")
            data = _run_fresh_load_child(
                tree_a,
                rel_b,
                base / "dest_1" / "plugins" / "aemu-harness",
                startup_imports,
            )
            self.assertTrue(data["installed"], msg=str(data))
            self.assertEqual(data["installer_marker"], "TREE_B_INSTALLER")
            self.assertEqual(data["bundle_marker"], "TREE_B_BUNDLE")
            bundle_files = data["bundle_files"]
            assert isinstance(bundle_files, dict)
            self.assertTrue(bundle_files)
            for mod_name, file_path in bundle_files.items():
                self.assertTrue(
                    Path(str(file_path)).resolve().is_relative_to(
                        rel_b.resolve()),
                    msg=f"{mod_name} loaded outside release_b: {file_path}",
                )

    def test_signature_change_pairing_in_child_interpreter(self) -> None:
        startup_imports = _extract_main_startup_import_source(MAIN_PY_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tree_a = _copy_minimal_tree(base / "tree_a")
            tree_b_sig = _copy_minimal_tree(base / "tree_b_sig")

            pb_sig_path = tree_b_sig / "src" / "install" / "plugin_bundle.py"
            pb_sig_addon = ("\n_orig_plan = plan_pstack_reconciliation\n"
                            "def plan_pstack_reconciliation_v2(\n"
                            "    source_dir, dest_dir, *, v2_required_token\n"
                            "):\n"
                            "    if v2_required_token != 'paired_v2_ok':\n"
                            "        raise ValueError('bad v2 token')\n"
                            "    return _orig_plan(source_dir, dest_dir)\n")
            pb_sig_path.write_text(
                pb_sig_path.read_text(encoding="utf-8") + pb_sig_addon,
                encoding="utf-8",
            )

            pi_sig_path = (tree_b_sig / "src" / "commands" / "harness" /
                           "plugin_installer.py")
            pi_sig_addon = (
                "\n_orig_install_harness_plugin = install_harness_plugin\n"
                "def install_harness_plugin(*args, **kwargs):\n"
                "    bundle = _load_plugin_bundle()\n"
                "    bundle.plan_pstack_reconciliation_v2(\n"
                "        kwargs['source_plugin_dir'],\n"
                "        kwargs['target_dir'],\n"
                "        v2_required_token='paired_v2_ok',\n"
                "    )\n"
                "    return _orig_install_harness_plugin(*args, **kwargs)\n")
            pi_sig_path.write_text(
                pi_sig_path.read_text(encoding="utf-8") + pi_sig_addon,
                encoding="utf-8",
            )

            rel_b_sig = build_release_layout(tree_b_sig, base / "release_b_sig")
            data = _run_fresh_load_child(
                tree_a,
                rel_b_sig,
                base / "dest_2" / "plugins" / "aemu-harness",
                startup_imports,
            )
            self.assertTrue(data["installed"], msg=str(data))

    def test_cold_install_resolves_sibling_bundle_on_first_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tree_a = _copy_minimal_tree(base / "tree_a")
            tree_b = _copy_minimal_tree(base / "tree_b")
            dest = base / "cold_dest" / "plugins" / "aemu-harness"
            pi_b = (tree_b / "src" / "commands" / "harness" /
                    "plugin_installer.py")

            script = textwrap.dedent(f"""\
                import importlib.util
                import json
                import sys
                from pathlib import Path
                sys.path.insert(0, {str(tree_a / 'src')!r})
                sys.path.insert(0, {str(tree_a)!r})
                assert "install" not in sys.modules
                orig_sys_path = list(sys.path)

                pi_b_path = Path({str(pi_b)!r})
                spec = importlib.util.spec_from_file_location(
                    "_cold_tree_b_pi", str(pi_b_path)
                )
                mod_b = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod_b)

                loaded_bundle = mod_b._load_plugin_bundle()
                loaded_bundle_file = getattr(loaded_bundle, "__file__", None)
                orphaned_after_load = sorted(
                    m for m in sys.modules
                    if m in ("install", "install.plugin_bundle")
                    or m.startswith("install.plugin_bundle_")
                )

                rep = mod_b.install_harness_plugin(
                    target_dir={str(dest)!r},
                    source_plugin_dir={str(tree_b / 'harness' / 'plugin')!r},
                    cli_command="emu-dev-cli",
                    cli_src_dir={str(tree_b / 'src')!r},
                )
                orphaned_after_call1 = sorted(
                    m for m in sys.modules
                    if m in ("install", "install.plugin_bundle")
                    or m.startswith("install.plugin_bundle_")
                )

                st = mod_b.get_harness_plugin_status(
                    target_dir={str(dest)!r},
                    source_plugin_dir={str(tree_b / 'harness' / 'plugin')!r},
                    cli_src_dir={str(tree_b / 'src')!r},
                )

                import install.plugin_bundle
                std_ok = install.plugin_bundle.DEFAULT_FS is not None
                std_file = getattr(install.plugin_bundle, "__file__", None)

                print(json.dumps({{
                    "installed": rep["installed"],
                    "refresh_due": st["refresh_due"],
                    "loaded_bundle_file": loaded_bundle_file,
                    "orphaned_after_load": orphaned_after_load,
                    "orphaned_after_call1": orphaned_after_call1,
                    "sys_path_unchanged": list(sys.path) == orig_sys_path,
                    "std_import_default_fs_ok": std_ok,
                    "std_import_file": std_file,
                }}))
            """)
            proc = _run_child_python(script)
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}",
            )
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(data["installed"])
            self.assertEqual(data["refresh_due"], "not_due")
            self.assertEqual(data["orphaned_after_load"], [])
            self.assertEqual(data["orphaned_after_call1"], [])
            self.assertTrue(data["sys_path_unchanged"])
            loaded_file = Path(str(data["loaded_bundle_file"])).resolve()
            self.assertTrue(
                loaded_file.is_relative_to(tree_b.resolve()),
                msg=f"Cold Call 1 loaded from wrong tree: {loaded_file}",
            )
            self.assertTrue(data["std_import_default_fs_ok"])
            std_file = Path(str(data["std_import_file"])).resolve()
            self.assertTrue(
                std_file.is_relative_to(tree_a.resolve()),
                msg=f"Standard import should use tree_a: {std_file}",
            )

    def test_cold_install_resolves_sibling_when_sys_path_tree_is_pre_cl(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pre_cl_tree_a = _copy_minimal_tree(base / "pre_cl_tree_a")
            for pb_file in (pre_cl_tree_a / "src" /
                            "install").glob("plugin_bundle*.py"):
                pb_file.unlink()
            tree_b = _copy_minimal_tree(base / "tree_b")
            dest = base / "cold_pre_cl" / "plugins" / "aemu-harness"
            pi_b = (tree_b / "src" / "commands" / "harness" /
                    "plugin_installer.py")

            script = textwrap.dedent(f"""\
                import importlib.util
                import json
                import sys
                from pathlib import Path
                sys.path.insert(0, {str(pre_cl_tree_a / 'src')!r})
                sys.path.insert(0, {str(pre_cl_tree_a)!r})
                assert "install" not in sys.modules
                orig_sys_path = list(sys.path)

                pi_b_path = Path({str(pi_b)!r})
                spec = importlib.util.spec_from_file_location(
                    "_cold_pre_cl_tree_b_pi", str(pi_b_path)
                )
                mod_b = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod_b)

                loaded_bundle = mod_b._load_plugin_bundle()
                loaded_bundle_file = getattr(loaded_bundle, "__file__", None)
                orphaned_after_load = sorted(
                    m for m in sys.modules
                    if m in ("install", "install.plugin_bundle")
                    or m.startswith("install.plugin_bundle_")
                )

                rep = mod_b.install_harness_plugin(
                    target_dir={str(dest)!r},
                    source_plugin_dir={str(tree_b / 'harness' / 'plugin')!r},
                    cli_command="emu-dev-cli",
                    cli_src_dir={str(tree_b / 'src')!r},
                )
                orphaned_after_call1 = sorted(
                    m for m in sys.modules
                    if m in ("install", "install.plugin_bundle")
                    or m.startswith("install.plugin_bundle_")
                )

                st = mod_b.get_harness_plugin_status(
                    target_dir={str(dest)!r},
                    source_plugin_dir={str(tree_b / 'harness' / 'plugin')!r},
                    cli_src_dir={str(tree_b / 'src')!r},
                )
                print(json.dumps({{
                    "installed": rep["installed"],
                    "refresh_due": st["refresh_due"],
                    "loaded_bundle_file": loaded_bundle_file,
                    "orphaned_after_load": orphaned_after_load,
                    "orphaned_after_call1": orphaned_after_call1,
                    "sys_path_unchanged": list(sys.path) == orig_sys_path,
                }}))
            """)
            proc = _run_child_python(script)
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}",
            )
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(data["installed"])
            self.assertEqual(data["refresh_due"], "not_due")
            self.assertEqual(data["orphaned_after_load"], [])
            self.assertEqual(data["orphaned_after_call1"], [])
            self.assertTrue(data["sys_path_unchanged"])
            loaded_file = Path(str(data["loaded_bundle_file"])).resolve()
            self.assertTrue(
                loaded_file.is_relative_to(tree_b.resolve()),
                msg=f"Cold pre-CL call loaded from wrong tree: {loaded_file}",
            )


class LazyResolutionFailureTest(unittest.TestCase):
    """Suite 21: Blocked / incompatible `plugin_bundle` fails closed."""

    def test_blocked_or_incompatible_bundle_returns_safe_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "keep.txt").write_text("do not touch\n", encoding="utf-8")
            snap_before = snapshot_tree(dest)

            install_pkg = sys.modules.get("install")
            had_mod = "install.plugin_bundle" in sys.modules
            saved_mod = sys.modules.get("install.plugin_bundle")
            had_attr = (install_pkg is not None and
                        hasattr(install_pkg, "plugin_bundle"))
            saved_attr = (getattr(install_pkg, "plugin_bundle", None)
                          if had_attr else None)

            cases = (
                ("unimportable_none", None, "plugin_bundle_unavailable"),
                (
                    "incompatible_standin",
                    types.SimpleNamespace(),
                    "status_exception",
                ),
            )
            for mode_label, replacement, expected_reason in cases:
                with self.subTest(case=mode_label):
                    try:
                        sys.modules["install.plugin_bundle"] = (
                            replacement  # type: ignore[assignment]
                        )
                        if (install_pkg is not None and
                                hasattr(install_pkg, "plugin_bundle")):
                            if replacement is None:
                                delattr(install_pkg, "plugin_bundle")
                            else:
                                setattr(
                                    install_pkg,
                                    "plugin_bundle",
                                    replacement,
                                )

                        rep = install_harness_plugin(
                            target_dir=dest,
                            source_plugin_dir=src,
                            cli_command="emu-dev-cli",
                        )
                        self.assertFalse(rep["installed"])
                        self.assertTrue(rep.get("error"))
                        self.assertEqual(
                            diff_snapshots(snap_before, snapshot_tree(dest)),
                            [],
                        )
                        rep["restarted_sidecar_pids"] = []

                        st = get_harness_plugin_status(
                            target_dir=dest,
                            source_plugin_dir=src,
                        )
                        self.assertEqual(st["refresh_due"], "unknown")
                        self.assertEqual(st["refresh_reason"], expected_reason)
                    finally:
                        if had_mod:
                            sys.modules["install.plugin_bundle"] = (
                                saved_mod  # type: ignore[assignment]
                            )
                        else:
                            sys.modules.pop("install.plugin_bundle", None)
                        if install_pkg is not None:
                            if had_attr:
                                setattr(
                                    install_pkg,
                                    "plugin_bundle",
                                    saved_attr,
                                )
                            elif hasattr(install_pkg, "plugin_bundle"):
                                delattr(install_pkg, "plugin_bundle")

            from install import plugin_bundle as restored_pb

            self.assertTrue(hasattr(restored_pb, "plan_pstack_reconciliation"))
            rep_ok = install_harness_plugin(
                target_dir=base / "ok_after" / "plugins" / "aemu-harness",
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
            )
            self.assertTrue(rep_ok["installed"], msg=str(rep_ok))

    def test_cli_startup_and_hook_succeed_when_bundle_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            broken_tree = _copy_minimal_tree(base / "broken_tree")
            for pb_file in (broken_tree / "src" /
                            "install").glob("plugin_bundle*.py"):
                pb_file.unlink()
            fake_home = base / "home"
            fake_home.mkdir()

            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env["HOME"] = str(fake_home)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(broken_tree / "src" / "__main__.py"),
                    "harness",
                    "hook",
                    "--event",
                    "pre-tool",
                ],
                input=json.dumps({
                    "tool_name": "Read",
                    "tool_input": {}
                }),
                text=True,
                capture_output=True,
                encoding="utf-8",
                env=env,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}",
            )


if __name__ == "__main__":
    unittest.main()
