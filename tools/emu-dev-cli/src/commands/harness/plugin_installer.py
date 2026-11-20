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

"""Installer and status inspector for the `aemu-harness` Jetski plugin."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import sys
import types
from typing import Any

# Old-process contract: all first-party imports in this file (module-level and
# lazy function-level) must match the literal `(module, name)` table in
# `tests/plugin_bundle_loader_contract_test.py`. Never import
# `install.plugin_bundle` at module top or use `@dataclass` here.
from commands.harness.constants import PLUGIN_DIR_NAME
from commands.harness.goldfish_libs import REUSABLE_LIBS_CATALOG
from commands.source_directory import (
    get_all_source_directories,
    get_source_directory,
)

LOGGER = logging.getLogger(__name__)
PLUGIN_EXECUTABLE_MODE: int = 0o755
# Rendered from `REUSABLE_LIBS_CATALOG` for the standalone AuxPane sidecar, which
# cannot import the CLI; the bundled file is an empty placeholder.
SIDECAR_LIBS_CATALOG_RELPATH: str = "sidecars/aemu_harness_ui/libs_catalog.json"
# The standalone AuxPane sidecar also gets a copy of the CLI's request checks.
SIDECAR_WEB_SECURITY_RELPATH: str = "sidecars/aemu_harness_ui/web_security.py"
_WEB_SECURITY_SRC: Path = Path(__file__).resolve().parents[2] / "core" / "web" / "security.py"
REQUIRED_PLUGIN_FILES: tuple[str, ...] = (
    "plugin.json",
    "hooks.json",
    "mcp_config.json",
    "rules/AGENTS.md",
    "rules/goldfish-library-reuse.md",
    "rules/error-messages-and-statusor.md",
    "rules/flake-and-sanitizer-debugging.md",
    "agents/aemu-harness-orchestrator.md",
    "agents/aemu-code-reviewer.md",
    "agents/aemu-flake-hunter.md",
    "sidecars/aemu_harness_ui/sidecar.json",
    "sidecars/aemu_harness_ui/server.py",
    SIDECAR_WEB_SECURITY_RELPATH,
    "sidecars/aemu_gerrit_ui/sidecar.json",
    "sidecars/aemu_gerrit_ui/server.py",
)

def get_default_plugin_dest_dir(
    home_dir: Path | str | None = None,
    scope: str = "global",
    workspace_dir: Path | str | None = None,
) -> Path:
    """Returns `~/.gemini/config/plugins/aemu-harness` (global) or `<workspace>/.agent/plugins/aemu-harness` (workspace)."""
    if (scope or "global").strip().lower() == "workspace":
        ws_root = Path(workspace_dir) if workspace_dir else Path.cwd()
        return ws_root / ".agent" / "plugins" / PLUGIN_DIR_NAME
    base_home = Path(home_dir) if home_dir else Path.home()
    return base_home / ".gemini" / "config" / "plugins" / PLUGIN_DIR_NAME


def _candidate_plugin_dirs_for_root(root: Path) -> list[Path]:
    """Returns candidate `harness/plugin` paths relative to a workspace or tool root."""
    return [
        root / "hardware" / "google" / "aemu" / "tools" / "emu-dev-cli" / "harness" / "plugin",
        root / "tools" / "emu-dev-cli" / "harness" / "plugin",
        root / "harness" / "plugin",
        root,
    ]


def resolve_bundled_plugin_source_dir(
    explicit_source_dir: Path | str | None = None,
) -> Path | None:
    """Locates the bundled `harness/plugin` directory.

    Args:
        explicit_source_dir: Explicit plugin/workspace root, or `None` to
            auto-discover from this tree, cwd, and configured source dirs.

    Returns:
        Matching `harness/plugin` directory `Path`, or `None` if not found.
    """
    if explicit_source_dir is not None:
        explicit_str = str(explicit_source_dir)
        if not explicit_str:
            return None
        explicit_path = Path(explicit_str)
        for cand in _candidate_plugin_dirs_for_root(explicit_path):
            # Use lexists (not is_file) so broken-symlink or directory
            # `plugin.json` entries reach strict validation.
            if os.path.lexists(cand / "plugin.json"):
                return cand
        return None

    here = Path(__file__).resolve()
    candidates: list[Path] = [
        here.parents[3] / "harness" / "plugin",
        here.parents[2] / "harness" / "plugin",
        Path.home() / ".android" / "emu-dev-cli" / "lib" / "harness" / "plugin",
    ]

    # Search upward from the current working directory
    try:
        cwd = Path.cwd().resolve()
        for parent in [cwd] + list(cwd.parents):
            candidates.extend(_candidate_plugin_dirs_for_root(parent))
    except OSError:
        pass

    # Search configured source directories (e.g. emu-main-next in ~/.android/emu-dev-cli.json)
    for branch in ("emu-main-next", "emu-main-dev", "git_main"):
        try:
            branch_src = get_source_directory(branch)
        except Exception:
            branch_src = None
        if branch_src:
            candidates.extend(_candidate_plugin_dirs_for_root(Path(branch_src)))

    try:
        for entry in get_all_source_directories():
            src_str = entry.get("path") if isinstance(entry, dict) else entry
            if src_str and isinstance(src_str, str):
                candidates.extend(_candidate_plugin_dirs_for_root(Path(src_str)))
    except Exception:
        pass

    for cand in candidates:
        if (cand / "plugin.json").is_file():
            return cand
    return None


def resolve_emu_dev_cli_command() -> str:
    """Resolves the best executable command string for invoking `emu-dev-cli` from hooks."""
    which_bin = shutil.which("emu-dev-cli")
    if which_bin:
        return which_bin

    home = Path.home()
    for candidate in (
        home / ".android" / "bin" / "emu-dev-cli",
        home / ".local" / "bin" / "emu-dev-cli",
        home / ".android" / "emu-dev-cli" / "emu-dev-cli",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    main_py = Path(__file__).resolve().parents[2] / "__main__.py"
    if main_py.is_file():
        return f"{sys.executable} {main_py}"

    return "emu-dev-cli"


def _is_plugin_bundle_module(module_name: str) -> bool:
    """Returns True iff `module_name` belongs to `install.plugin_bundle*`."""
    return module_name == "install.plugin_bundle" or module_name.startswith(
        "install.plugin_bundle_"
    )


def _evict_mismatched_bundle_modules(
    sibling_dir: Path,
    install_pkg: Any,
) -> None:
    """Evicts cached `install.plugin_bundle*` modules from other trees."""
    for full_name in list(sys.modules):
        if not _is_plugin_bundle_module(full_name):
            continue
        mod_name = full_name.removeprefix("install.")
        sibling_file = sibling_dir / f"{mod_name}.py"
        cached = sys.modules.get(full_name)
        cached_file = getattr(cached, "__file__", None) if cached else None
        if sibling_file.is_file() and isinstance(cached_file, str):
            if Path(cached_file).resolve() != sibling_file.resolve():
                sys.modules.pop(full_name, None)
                if install_pkg is not None and hasattr(install_pkg, mod_name):
                    delattr(install_pkg, mod_name)


def _load_plugin_bundle() -> types.ModuleType:
    """Lazily imports `install.plugin_bundle`, preferring this tree's copy."""
    sibling_dir = Path(__file__).resolve().parents[2] / "install"
    sibling_str, sibling_resolved = str(sibling_dir), sibling_dir.resolve()
    has_sibling = sibling_dir.is_dir()

    for use_stub in (False, True):
        install_pkg = sys.modules.get("install")
        pkg_path = getattr(install_pkg, "__path__", None)
        inserted_pkg_path = False
        pre_existing: set[str] = set()
        if has_sibling:
            _evict_mismatched_bundle_modules(sibling_dir, install_pkg)
            if use_stub:
                # Cold-install sibling fallback without mutating `sys.path`.
                pre_existing = {
                    n for n in sys.modules if _is_plugin_bundle_module(n)
                }
                stub_pkg = types.ModuleType("install")
                stub_pkg.__path__ = [sibling_str]
                sys.modules["install"] = stub_pkg
            elif pkg_path is not None and (
                not pkg_path or pkg_path[0] != sibling_str):
                pkg_path.insert(0, sibling_str)
                inserted_pkg_path = True
        try:
            from install import plugin_bundle
        except ImportError:
            if (not use_stub and has_sibling and install_pkg is None and
                    sys.modules.get("install.plugin_bundle", True) is not None):
                for name in [
                        "install",
                        *[
                            n for n in sys.modules
                            if _is_plugin_bundle_module(n)
                        ],
                ]:
                    sys.modules.pop(name, None)
                continue
            raise
        finally:
            if use_stub:
                for name in ["install", *[n for n in sys.modules
                             if _is_plugin_bundle_module(n) and
                             n not in pre_existing]]:
                    sys.modules.pop(name, None)
            if inserted_pkg_path and pkg_path and sibling_str in pkg_path:
                pkg_path.remove(sibling_str)
        loaded_file = getattr(plugin_bundle, "__file__", None)
        if (not use_stub and has_sibling and install_pkg is None and
                isinstance(loaded_file, str) and
                Path(loaded_file).resolve().parent != sibling_resolved):
            for name in ["install", *[n for n in sys.modules
                         if _is_plugin_bundle_module(n)]]:
                sys.modules.pop(name, None)
            continue
        return plugin_bundle
    raise ModuleNotFoundError("install.plugin_bundle")


def _resolve_cli_root(cli_src_dir: Path | str | None) -> Path:
    """Resolves `cli_src_dir` or falls back to this file's `src/` root."""
    if cli_src_dir:
        return Path(cli_src_dir).resolve()
    return Path(__file__).resolve().parents[2]


def _build_bundle_spec(bundle: Any) -> Any:
    """Builds the frozen `PluginBundleSpec` from module layout constants."""
    return bundle.PluginBundleSpec(
        required_plugin_files=REQUIRED_PLUGIN_FILES,
        sidecar_libs_catalog_relpath=SIDECAR_LIBS_CATALOG_RELPATH,
        sidecar_web_security_relpath=SIDECAR_WEB_SECURITY_RELPATH,
        reusable_libs_catalog=REUSABLE_LIBS_CATALOG,
        executable_mode=PLUGIN_EXECUTABLE_MODE,
    )


def _log_bundle_problems(problems: Any) -> None:
    """Logs each structured `BundleProblem` at WARNING level off stdout."""
    for p in problems:
        LOGGER.warning(
            "aemu-harness plugin problem [%s] %s: %s", p.code, p.path, p.detail
        )


def _make_fallback_install_report(
    dest_dir_str: str,
    resolved_cli: str,
    pstack_skills: str | None,
    error: str,
    extra_problem: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Builds fallback install report matching `plugin_bundle.py` schema."""
    req_mode = "auto" if pstack_skills is None else str(pstack_skills)
    none_keys = ("effective_mode", "decision_origin", "sibling_target")
    return {
        "installed": False,
        "plugin_dir": dest_dir_str,
        "cli_command": resolved_cli,
        "installed_files": [],
        "error": error,
        "pstack_skills": {
            **dict.fromkeys(none_keys),
            "requested_mode": req_mode,
            "sibling_kind": "unknown",
            "pruned": [],
            "problems": [extra_problem] if extra_problem is not None else [],
        },
    }


def _make_fallback_status(
    dest_dir_str: str, cli_cmd: str, refresh_reason: str, error: str
) -> dict[str, Any]:
    """Builds fallback status dict matching `plugin_bundle.py` schema."""
    none_keys = (
        "installed_version", "stamped_mode", "sibling_target",
        "probed_mode", "expected_version",
    )
    entry = {"code": "status_exception", "path": dest_dir_str, "detail": error}
    return {
        **dict.fromkeys(none_keys),
        "installed": False,
        "plugin_dir": dest_dir_str,
        "present_files": [],
        "missing_files": list(REQUIRED_PLUGIN_FILES),
        "cli_command": cli_cmd,
        "stamp_kind": "unknown",
        "sibling_kind": "unknown",
        "refresh_due": "unknown",
        "refresh_reason": refresh_reason,
        "problems": [entry],
    }


def install_harness_plugin(
    target_dir: Path | str | None = None,
    source_plugin_dir: Path | str | None = None,
    cli_command: str | None = None,
    scope: str = "global",
    workspace_dir: Path | str | None = None,
    cli_src_dir: Path | str | None = None,
    pstack_skills: str | None = None,
    fs: Any = None,
) -> dict[str, Any]:
    """Installs the `aemu-harness` plugin into global or workspace dir."""
    dest_dir_str = str(target_dir) if target_dir else ""
    resolved_cli = cli_command or ""
    report: dict[str, Any] | None = None
    problems: list[Any] = []
    try:
        dest_dir = (
            Path(target_dir) if target_dir else get_default_plugin_dest_dir(
                scope=scope, workspace_dir=workspace_dir))
        dest_dir_str = str(dest_dir)
        resolved_cli = cli_command or resolve_emu_dev_cli_command()
        src_dir = resolve_bundled_plugin_source_dir(source_plugin_dir)
        if not src_dir or not src_dir.is_dir():
            err = "Could not locate bundled 'harness/plugin' directory."
            LOGGER.warning("aemu-harness plugin install refused: %s", err)
            return _make_fallback_install_report(
                dest_dir_str, resolved_cli, pstack_skills, err)
        bundle = _load_plugin_bundle()
        use_fs = fs if fs is not None else bundle.DEFAULT_FS
        res = bundle.execute_reconciled_install(
            src_dir=src_dir,
            dest_dir=dest_dir,
            cli_root=_resolve_cli_root(cli_src_dir),
            resolved_cli=resolved_cli,
            requested_mode=pstack_skills,
            spec=_build_bundle_spec(bundle),
            fallback_web_security_src=_WEB_SECURITY_SRC,
            fs=use_fs,
        )
        report = res.report
        problems = list(res.problems)
        if report["installed"]:
            _enable_plugin_and_sidecar_in_config(dest_dir, use_fs)
        _log_bundle_problems(problems)
        if not report["installed"] and "error" in report:
            LOGGER.warning(
                "aemu-harness plugin install %s: %s",
                res.outcome, report["error"])
        return report
    except Exception as exc:
        _log_bundle_problems(problems)
        err = f"Plugin install failed: {type(exc).__name__}: {exc}"
        LOGGER.warning("aemu-harness plugin install failed: %s", err)
        extra = {
            "code": "install_exception",
            "path": dest_dir_str,
            "detail": err,
        }
        if report is None:
            return _make_fallback_install_report(
                dest_dir_str, resolved_cli, pstack_skills, err, extra)
        report["installed"] = False
        report["error"] = err
        report["pstack_skills"]["problems"] = [
            p._asdict() for p in problems
        ] + [extra]
        return report


def _enable_plugin_and_sidecar_in_config(dest_dir: Path, fs: Any) -> None:
    """Enables `aemu-harness` and its UI sidecars in `config.json`."""
    try:
        if dest_dir.parent.name != "plugins":
            return
        config_json = dest_dir.parents[1] / "config.json"
        data: dict[str, Any] = {}
        try:
            raw = fs.read_bytes(config_json).decode("utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if not isinstance(loaded, dict):
                    return
                data = loaded
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            pass
        plugins_cfg = data.setdefault("plugins", {})
        if isinstance(plugins_cfg, dict):
            plugin_entry = plugins_cfg.setdefault(PLUGIN_DIR_NAME, {})
            if isinstance(plugin_entry, dict):
                plugin_entry["enabled"] = True
        sidecars_cfg = data.setdefault("sidecars", {})
        if isinstance(sidecars_cfg, dict):
            for sidecar_id in ("aemu_harness_ui", "aemu_gerrit_ui"):
                sidecar_entry = sidecars_cfg.setdefault(
                    f"{PLUGIN_DIR_NAME}/{sidecar_id}", {}
                )
                if isinstance(sidecar_entry, dict):
                    sidecar_entry["enabled"] = True
        fs.write_text(config_json, json.dumps(data, indent=2) + "\n")
    except (OSError, ValueError, TypeError, RecursionError):
        # Auto-enabling plugin/sidecars in config.json is best-effort so a
        # corrupt or read-only user config never fails bundle installation.
        pass


def uninstall_harness_plugin(
    target_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Removes the installed `aemu-harness` plugin directory."""
    dest_dir = Path(target_dir) if target_dir else get_default_plugin_dest_dir()
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
        return {
            "removed": True,
            "plugin_dir": str(dest_dir),
        }
    return {
        "removed": False,
        "plugin_dir": str(dest_dir),
    }


def get_harness_plugin_status(
    target_dir: Path | str | None = None,
    source_plugin_dir: Path | str | None = None,
    cli_src_dir: Path | str | None = None,
    fs: Any = None,
) -> dict[str, Any]:
    """Inspects `aemu-harness` install state, stamp mode, and refresh status."""
    dest_dir_str = str(target_dir) if target_dir else ""
    cli_cmd = ""
    loading_bundle = False
    try:
        dest_dir = (
            Path(target_dir) if target_dir else get_default_plugin_dest_dir()
        )
        dest_dir_str = str(dest_dir)
        cli_cmd = resolve_emu_dev_cli_command()
        loading_bundle = True
        bundle = _load_plugin_bundle()
        loading_bundle = False
        use_fs = fs if fs is not None else bundle.DEFAULT_FS
        src_dir = resolve_bundled_plugin_source_dir(source_plugin_dir)
        valid_src = src_dir if src_dir and src_dir.is_dir() else None
        res = bundle.inspect_installed_plugin_status(
            dest_dir=dest_dir,
            src_dir=valid_src,
            cli_root=_resolve_cli_root(cli_src_dir),
            cli_command=cli_cmd,
            spec=_build_bundle_spec(bundle),
            fs=use_fs,
        )
        _log_bundle_problems(res.problems)
        if res.error is not None:
            LOGGER.warning("aemu-harness plugin status failed: %s", res.error)
        return res.status
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        LOGGER.warning("aemu-harness plugin status failed: %s", err)
        reason = ("plugin_bundle_unavailable"
                  if loading_bundle else "status_exception")
        return _make_fallback_status(dest_dir_str, cli_cmd, reason, err)
