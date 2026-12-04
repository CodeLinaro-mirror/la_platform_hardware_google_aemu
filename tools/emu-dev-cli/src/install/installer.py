import importlib.util
import logging
import os
from pathlib import Path
import platform
import shlex
import signal
import subprocess
import sys

RELEASE_SRC_ASSET_EXTENSIONS: tuple[str, ...] = (".py", ".html", ".md", ".css", ".js", ".json")

from install.installer_fs_ops import (
    collect_skill_candidates,
    ensure_managed_dir,
    is_managed_path,
    proc_pid_matches_uid,
    read_first_skill_content,
    reconcile_plugin_asset,
    resolve_session_user_fs,
    safe_copy_file,
    safe_symlink,
    safe_write_text,
)
from install.installer_runfiles import (
    copy_src_tree_to_release_lib,
    extract_built_runfiles,
    install_companion_binary,
)
from install.user_home_fs import (
    TargetUserIdentity,
    UserHomeFs,
    build_plugin_bundle_fs_adapter,
    resolve_target_user_identity,
)
from lib.bazel import BAZEL_RUNNER_SUBPROCESS_KWARGS_API, BazelRunner
from lib.output import print_result
from lib.source_config import (
    SOURCE_CONFIG_USER_HOME_FS_API,
    ensure_codesearch_urls_config,
    get_all_source_directories,
    get_source_directory,
)
from install.resource_monitor_bundle import (
    built_runfiles_candidates,
    copy_resource_monitor_to_release_lib,
)
from lib.version import (
    UNKNOWN_COMMIT,
    VERSION_TEXT_WRITER_API_VERSION,
    inspect_source_version,
    write_installed_version,
)
from lib.workspace import WorkspacePathResolver

# Imported at module load so an older `emu-dev-cli update` process with warm
# `lib.{bazel,source_config,version}` modules raises `ImportError` before any
# file mutations begin and falls back cleanly to its bundled installer hooks.
_LIB_API_SENTINELS = (
    BAZEL_RUNNER_SUBPROCESS_KWARGS_API,
    SOURCE_CONFIG_USER_HOME_FS_API,
    VERSION_TEXT_WRITER_API_VERSION,
)


def _exec_fresh_module(mod_name: str, spec) -> object:
    mod = importlib.util.module_from_spec(spec)
    prev = sys.modules.get(mod_name)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except BaseException:
        sys.modules.pop(mod_name, None)
        if prev is not None:
            sys.modules[mod_name] = prev
        raise


def _load_install_sibling(module_name: str):
    """Loads an `install` sibling from this file's directory during dynamic self-update.

    Sibling modules loaded under `_emu_dev_cli_source_install_*` must remain mutually
    independent and must not import one another via `install.<sibling>`, which would
    silently resolve stale pre-update entries cached in `sys.modules`.
    """
    sibling_path = Path(__file__).resolve().parent / f"{module_name}.py"
    fresh_name = f"_emu_dev_cli_source_install_{module_name}"
    spec = importlib.util.spec_from_file_location(fresh_name, str(sibling_path))
    if spec is None or spec.loader is None:
        raise ImportError(
            f"Could not load sibling module '{sibling_path}': import spec or loader unavailable. "
            "Verify the file exists or re-run 'emu-dev-cli update'."
        )
    return _exec_fresh_module(fresh_name, spec)


if __name__ == "install.installer":
    from install import legacy_cleanup as _legacy_cleanup
else:
    _legacy_cleanup = _load_install_sibling("legacy_cleanup")

cleanup_legacy_workspace_files = _legacy_cleanup.cleanup_legacy_workspace_files


def detect_default_install_path(
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
):
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    system = platform.system().lower()
    if system == "windows":
        local_appdata = os.environ.get(
            "LOCALAPPDATA", str(ident.home_dir / "AppData" / "Local"))
        emu_dev_dir = Path(local_appdata) / "Google" / "EmuDevCLI"
        ensure_managed_dir(emu_dev_dir, ufs)
        return str(emu_dev_dir / "emu-dev-cli.exe")
    else:
        try:
            android_bin = os.path.join(str(ident.home_dir), ".android", "bin")
            ensure_managed_dir(android_bin, ufs)
            return os.path.join(android_bin, "emu-dev-cli")
        except OSError:
            fallback = get_fallback_install_path(target_identity=ident)
            ensure_managed_dir(os.path.dirname(fallback), ufs)
            return fallback


def get_fallback_install_path(target_identity: TargetUserIdentity |
                              None = None):
    ident = (target_identity
             if target_identity is not None else resolve_target_user_identity())
    home_str = str(ident.home_dir)
    if platform.system().lower() == "windows":
        return os.path.join(home_str, "bin", "emu-dev-cli.exe")
    return os.path.join(home_str, ".local", "bin", "emu-dev-cli")


def get_release_package_directory(dest_path,
                                  target_identity: TargetUserIdentity |
                                  None = None):
    """Returns the dedicated release package root directory."""
    del dest_path
    return str(_default_user_release_dir(target_identity=target_identity))


def copy_src_to_release_lib(src_dir,
                            release_lib_dir,
                            user_fs: UserHomeFs | None = None):
    """Copies python modules, workflows, docs, skills, and harness assets."""
    copy_src_tree_to_release_lib(src_dir,
                                 release_lib_dir,
                                 RELEASE_SRC_ASSET_EXTENSIONS,
                                 user_fs=user_fs)


def resolve_source_directory(source_dir=None):
    if source_dir:
        for cand in (
            os.path.join(
                source_dir, "hardware", "google", "aemu", "tools", "emu-dev-cli", "src"
            ),
            os.path.join(source_dir, "tools", "emu-dev-cli", "src"),
            os.path.join(source_dir, "src"),
            source_dir,
        ):
            if os.path.isfile(os.path.join(cand, "__main__.py")):
                return cand
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_built_artifact(
    source_workspace,
    target,
    binary_name=None,
    *,
    target_identity: TargetUserIdentity | None = None,
):
    """Dynamically resolves built artifact via BazelRunner cquery."""
    del binary_name
    is_windows = platform.system().lower() == "windows"
    src_path = Path(source_workspace)

    try:
        sub_kwargs = (target_identity.build_subprocess_kwargs()
                      if target_identity is not None else
                      resolve_target_user_identity().build_subprocess_kwargs())
        runner = (BazelRunner(source_dir=src_path, subprocess_kwargs=sub_kwargs)
                  if sub_kwargs else BazelRunner(source_dir=src_path))
        artifacts = runner.query_artifacts([target], cwd=src_path)
        for art in artifacts:
            if art.is_file() and (is_windows or os.access(art, os.X_OK)):
                return str(art)
    except Exception as e:
        sys.stderr.write(
            f"ℹ️ Note: dynamic Bazel cquery for {target} failed ({e}).\n"
        )

    return None


def _resolve_version_source_dir(
    source_dir: str | None,
    *,
    target_identity: TargetUserIdentity | None = None,
) -> str | None:
    """Resolves the source directory to inspect when recording `version.json`."""
    if source_dir is not None:
        return source_dir
    module_dir = str(Path(__file__).resolve().parent)
    if inspect_source_version(module_dir)["commit"] != UNKNOWN_COMMIT:
        return module_dir
    ident = (target_identity
             if target_identity is not None else resolve_target_user_identity())
    return get_source_directory("emu-main-next", home_dir=ident.home_dir)


def install_launcher_wrapper(
    built_bin,
    dest_path,
    source_dir=None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    refresh_plugin: bool = True,
    pstack_skills: str | None = None,
):
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    release_dir = get_release_package_directory(dest_path,
                                                target_identity=ident)
    release_lib_dir = os.path.join(release_dir, "lib")
    ensure_managed_dir(release_dir, ufs)
    ensure_managed_dir(release_lib_dir, ufs)

    # 1. Stage compiled C++ launcher binary into release directory.
    is_windows = platform.system().lower() == "windows"
    release_bin = os.path.join(
        release_dir, "emu-dev-cli.exe" if is_windows else "emu-dev-cli")
    if (
        os.path.exists(built_bin)
        and os.path.abspath(built_bin) != os.path.abspath(release_bin)
        and not built_bin.endswith(".py")
    ):
        safe_copy_file(built_bin,
                       release_bin,
                       ufs,
                       mode=None if is_windows else 0o755)

    # 2. Copy python source code and runfiles assets into release/lib/.
    src_dir = resolve_source_directory(source_dir)
    copy_src_to_release_lib(src_dir, release_lib_dir, user_fs=ufs)
    extract_built_runfiles(built_bin, release_lib_dir, user_fs=ufs)

    copy_resource_monitor_to_release_lib(
        src_dir,
        release_lib_dir,
        built_runfiles_candidates(built_bin),
        copy_fn=lambda src, dst: safe_copy_file(src, dst, ufs),
        mkdir_fn=lambda path: ensure_managed_dir(path, ufs),
    )

    # Copy advisor / crashreport companion binaries if built.
    source_workspace = source_dir or get_source_directory(
        "emu-main-next", home_dir=ident.home_dir)
    if not source_workspace or not os.path.exists(source_workspace):
        source_workspace = resolve_source_directory(source_dir)

    if source_workspace:
        exe_suffix = ".exe" if is_windows else ""
        advisor_src = resolve_built_artifact(
            source_workspace,
            target="@goldfish//emulator/crashreport/tool/advisor:advisor",
            binary_name=f"advisor{exe_suffix}",
            target_identity=ident,
        )
        if advisor_src and os.path.exists(advisor_src):
            install_companion_binary(
                advisor_src,
                release_lib_dir,
                f"advisor{exe_suffix}",
                user_fs=ufs,
                include_runfiles=True,
            )
        crashreport_src = resolve_built_artifact(
            source_workspace,
            target="@goldfish//emulator/crashreport/tool:crashreport",
            binary_name=f"crashreport{exe_suffix}",
            target_identity=ident,
        )
        if crashreport_src and os.path.exists(crashreport_src):
            install_companion_binary(
                crashreport_src,
                release_lib_dir,
                f"crashreport{exe_suffix}",
                user_fs=ufs,
            )

    # 3. Create PATH executable symlink pointing to release_bin.
    dest_dir = os.path.dirname(str(dest_path))
    if dest_dir:
        ensure_managed_dir(dest_dir, ufs)

    if os.path.abspath(str(dest_path)) != os.path.abspath(release_bin):
        try:
            safe_symlink(release_bin, str(dest_path), ufs)
        except OSError:
            safe_copy_file(
                release_bin,
                str(dest_path),
                ufs,
                mode=None if is_windows else 0o755,
            )

    version_writer = (ufs.atomic_write_text if is_managed_path(
        release_dir, ufs) else None)
    write_installed_version(
        release_dir,
        source_dir=_resolve_version_source_dir(source_dir,
                                               target_identity=ident),
        text_writer=version_writer,
    )

    if (refresh_plugin and Path(release_dir).resolve()
            == _default_user_release_dir(target_identity=ident).resolve()):
        extra = ({"pstack_skills": pstack_skills}
                 if pstack_skills is not None else {})
        return refresh_installed_harness_plugin(
            str(dest_path),
            source_dir=source_dir,
            release_dir=release_dir,
            target_identity=ident,
            user_fs=ufs,
            **extra,
        )
    return None


def _default_user_release_dir(
    target_identity: TargetUserIdentity | None = None,) -> Path:
    """Returns the real user release root without test mocks on `get_release_package_directory`."""
    ident = (target_identity
             if target_identity is not None else resolve_target_user_identity())
    home_dir = str(ident.home_dir)
    if platform.system().lower() == "windows":
        local_appdata = os.environ.get(
            "LOCALAPPDATA", os.path.join(home_dir, "AppData", "Local")
        )
        return Path(local_appdata) / "Google" / "EmuDevCLI"
    return Path(home_dir) / ".android" / "emu-dev-cli"


def _matching_sidecar_pid_from_proc(
    entry: os.DirEntry[str],
    sidecars_dir: Path,
    self_pid: int,
    proc_root: Path,
) -> int | None:
    """Returns PID when `entry` is a running `server.py` inside `sidecars_dir`."""
    if not entry.name.isdigit():
        return None
    pid = int(entry.name)
    if pid == self_pid:
        return None
    try:
        link_target = os.readlink(proc_root / entry.name / "cwd").removeprefix("\\\\?\\")
        proc_cwd = Path(link_target).resolve()
        if proc_cwd.is_relative_to(sidecars_dir):
            return pid
    except OSError:
        pass
    try:
        raw_cmd = (proc_root / entry.name / "cmdline").read_bytes().decode(
            "utf-8", errors="ignore"
        )
        for token in raw_cmd.split("\x00"):
            if "server.py" in token and Path(token).resolve().is_relative_to(sidecars_dir):
                return pid
    except OSError:
        return None
    return None


def _capture_sidecar_launch_spec(proc_root: Path, pid: int) -> dict | None:
    """Captures `cmdline`, `cwd`, and `environ` of a running sidecar process before restart."""
    pdir = proc_root / str(pid)
    try:
        raw_cmd = (pdir / "cmdline").read_bytes().decode("utf-8", errors="ignore")
        cmdline = [tok for tok in raw_cmd.split("\x00") if tok]
        if not cmdline:
            return None
        cwd = str(Path(os.readlink(pdir / "cwd")).resolve())
        env = os.environ.copy()
        try:
            raw_env = (pdir / "environ").read_bytes().decode("utf-8", errors="ignore")
            parsed_env = {}
            for item in raw_env.split("\x00"):
                if "=" in item:
                    k, v = item.split("=", 1)
                    if k:
                        parsed_env[k] = v
            if parsed_env:
                env = parsed_env
        except OSError:
            pass
        return {"cmdline": cmdline, "cwd": cwd, "env": env}
    except OSError:
        return None


def _respawn_sidecar_if_needed(
    spec: dict,
    old_pid: int,
    sidecars_dir: Path,
    scan_root: Path,
    *,
    target_identity: TargetUserIdentity | None = None,
) -> None:
    """Waits briefly for `old_pid` to exit and respawns `spec` if not already respawned."""
    import time

    for _ in range(12):
        try:
            os.kill(old_pid, 0)
            time.sleep(0.05)
        except OSError:
            break
    time.sleep(0.1)
    self_pid = os.getpid()
    try:
        for entry in os.scandir(scan_root):
            new_pid = _matching_sidecar_pid_from_proc(entry, sidecars_dir, self_pid, scan_root)
            if new_pid is not None and new_pid != old_pid:
                try:
                    new_cwd = str(Path(os.readlink(scan_root / str(new_pid) / "cwd")).resolve())
                    if new_cwd == spec["cwd"]:
                        return
                except OSError:
                    continue
    except OSError:
        pass
    ident = (target_identity
             if target_identity is not None else resolve_target_user_identity())
    extra_kwargs = ident.build_subprocess_kwargs(base_env=spec["env"])
    spawn_env = extra_kwargs.pop("env", spec["env"])
    try:
        subprocess.Popen(
            spec["cmdline"],
            cwd=spec["cwd"],
            env=spawn_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            **extra_kwargs,
        )
    except OSError:
        pass


def restart_running_harness_sidecars(
    plugin_dir: Path,
    proc_root: Path | None = None,
    *,
    target_identity: TargetUserIdentity | None = None,
) -> list[int]:
    """Terminates running `aemu-harness` sidecars owned by `target_identity`."""
    sidecars_dir = (Path(plugin_dir) / "sidecars").resolve()
    scan_root = Path(proc_root) if proc_root else Path("/proc")
    if not sidecars_dir.is_dir() or not scan_root.is_dir():
        return []

    ident = (target_identity
             if target_identity is not None else resolve_target_user_identity())
    restarted_pids: list[int] = []
    specs_to_respawn: list[tuple[int, dict]] = []
    self_pid = os.getpid()
    try:
        entries = list(os.scandir(scan_root))
    except OSError:
        return []

    for entry in entries:
        pid = _matching_sidecar_pid_from_proc(entry, sidecars_dir, self_pid, scan_root)
        if pid is None:
            continue
        if sys.platform != "win32" and not proc_pid_matches_uid(
                scan_root, pid, ident.uid):
            continue
        spec = _capture_sidecar_launch_spec(scan_root, pid) if proc_root is None else None
        if spec is not None and "ANTIGRAVITY_SIDECAR_WEB_PORT" in (spec.get("env") or {}):
            # Managed by Jetski SidecarManager; do not send raw SIGTERM (causes 'signal: terminated' UI error).
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            restarted_pids.append(pid)
            if spec is not None:
                specs_to_respawn.append((pid, spec))
        except OSError:
            continue

    for old_pid, spec in specs_to_respawn:
        _respawn_sidecar_if_needed(spec,
                                   old_pid,
                                   sidecars_dir,
                                   scan_root,
                                   target_identity=ident)
    return restarted_pids


def _load_fresh_plugin_installer_module(release_dir: str | None):
    """Loads updated `plugin_bundle_installer.py` from `release_dir/lib`."""
    import importlib.util

    fresh_py = (Path(release_dir) / "lib" / "install" /
                "plugin_bundle_installer.py") if release_dir else None
    if fresh_py and fresh_py.is_file():
        mod_name = "_emu_dev_cli_fresh_plugin_installer"
        spec = importlib.util.spec_from_file_location(mod_name, str(fresh_py))
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            prev = sys.modules.get(mod_name)
            # Register before exec_module so `@dataclass` works on Python 3.10+.
            sys.modules[mod_name] = mod
            try:
                spec.loader.exec_module(mod)
                return mod
            except BaseException:
                sys.modules.pop(mod_name, None)
                if prev is not None:
                    sys.modules[mod_name] = prev
                raise
    from install import plugin_bundle_installer as mod
    return mod


def refresh_installed_harness_plugin(
    dest_path: str,
    source_dir: str | None = None,
    release_dir: str | None = None,
    target_plugin_dir: Path | None = None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    pstack_skills: str | None = None,
) -> dict:
    """Re-installs `aemu-harness` if already present and restarts sidecars."""
    try:
        mod = _load_fresh_plugin_installer_module(release_dir)
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Could not import plugin_bundle_installer: %s", exc)
        return {"refreshed": False}

    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    plugin_dir = (Path(target_plugin_dir) if target_plugin_dir else
                  mod.get_default_plugin_dest_dir(home_dir=ident.home_dir))
    if not plugin_dir.is_dir():
        return {"refreshed": False, "plugin_dir": str(plugin_dir)}

    cli_src_dir = os.path.join(release_dir, "lib") if release_dir else None
    fs_adapter = build_plugin_bundle_fs_adapter(ufs)
    extra = ({"pstack_skills": pstack_skills}
             if pstack_skills is not None else {})
    report = mod.install_harness_plugin(
        target_dir=plugin_dir,
        source_plugin_dir=source_dir,
        cli_command=str(dest_path) if dest_path else None,
        cli_src_dir=cli_src_dir,
        fs=fs_adapter,
        **extra,
    )
    report["restarted_sidecar_pids"] = restart_running_harness_sidecars(
        plugin_dir, target_identity=ident)
    return report


def install_launcher_with_sudo(
    built_bin,
    dest_path,
    source_dir=None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
):
    if platform.system().lower() == "windows":
        return False
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    release_dir = get_release_package_directory(dest_path,
                                                target_identity=ident)
    release_lib_dir = os.path.join(release_dir, "lib")
    ensure_managed_dir(release_dir, ufs)
    ensure_managed_dir(release_lib_dir, ufs)

    release_bin = os.path.join(release_dir, "emu-dev-cli")
    safe_copy_file(built_bin, release_bin, ufs, mode=0o755)

    src_dir = resolve_source_directory(source_dir)
    copy_src_to_release_lib(src_dir, release_lib_dir, user_fs=ufs)
    version_writer = (ufs.atomic_write_text if is_managed_path(
        release_dir, ufs) else None)
    write_installed_version(
        release_dir,
        source_dir=_resolve_version_source_dir(source_dir,
                                               target_identity=ident),
        text_writer=version_writer,
    )

    quoted_dest_dir = shlex.quote(
        os.path.dirname(os.path.abspath(str(dest_path))))
    quoted_release_bin = shlex.quote(release_bin)
    quoted_dest = shlex.quote(str(dest_path))
    cmd = [
        "sudo",
        "sh",
        "-c",
        (f"mkdir -p {quoted_dest_dir} && "
         f"(ln -sf {quoted_release_bin} {quoted_dest} || "
         f"cp {quoted_release_bin} {quoted_dest})"),
    ]
    res = subprocess.run(cmd, check=False)
    return res.returncode == 0


def install_skill(
    source_dir=None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
):
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    home_dir = str(ident.home_dir)
    target_dirs = [
        os.path.join(home_dir, ".gemini", "config", "skills", "emu_dev_cli"),
        os.path.join(home_dir, ".gemini", "skills", "emu_dev_cli"),
    ]
    ws_skill = WorkspacePathResolver(
        "emu-main-next", home_dir=ident.home_dir).find_file(
            "hardware/google/aemu/tools/emu-dev-cli/skills/SKILL.md")
    candidates = collect_skill_candidates(source_dir, __file__, home_dir,
                                          ws_skill)
    content = read_first_skill_content(candidates, user_fs=ufs)
    if not content:
        searched = ", ".join(c for c in candidates if c)
        sys.stderr.write(
            f"⚠️ Warning: Could not locate skills/SKILL.md to install (searched: {searched}). "
            "Configure the workspace path with 'emu-dev-cli source-directory set emu-main-next <path>' or pass --source-dir.\n"
        )
        return []
    installed_files = []
    for target_dir in target_dirs:
        try:
            skill_file = os.path.join(target_dir, "SKILL.md")
            safe_write_text(skill_file, content, ufs)
            installed_files.append(skill_file)
        except OSError as e:
            sys.stderr.write(
                f"⚠️ Warning: Could not install skill to {target_dir}: {e}\n"
            )
    return installed_files


def reconcile_agent_assets(
    dest_path: str | Path,
    *,
    release_dir: str | None = None,
    refresh_plugin_only: bool = False,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    pstack_skills: str | None = None,
) -> dict:
    """Reconciles skills, `aemu-harness` plugin, sidecars, and user config."""
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    dest_str = str(dest_path) if dest_path else ""
    rel_dir = (str(release_dir) if release_dir is not None else
               get_release_package_directory(dest_str, target_identity=ident))
    skill_files = install_skill(target_identity=ident, user_fs=ufs)
    extra = ({"pstack_skills": pstack_skills}
             if pstack_skills is not None else {})
    if refresh_plugin_only:
        harness_report = refresh_installed_harness_plugin(
            dest_str,
            release_dir=rel_dir,
            target_identity=ident,
            user_fs=ufs,
            **extra,
        )
    else:
        harness_report = reconcile_plugin_asset(
            _load_fresh_plugin_installer_module,
            dest_str,
            rel_dir,
            None,
            None,
            ident.home_dir,
            build_plugin_bundle_fs_adapter(ufs),
            lambda pdir: restart_running_harness_sidecars(
                pdir, target_identity=ident),
            **extra,
        )
    ensure_codesearch_urls_config(home_dir=ident.home_dir,
                                  text_writer=ufs.atomic_write_text)
    return {
        "skill_files": skill_files,
        "harness_plugin": harness_report,
        "codesearch_urls_updated": True,
        "plugin_installed": bool(harness_report.get("installed")),
    }



def print_path_instructions(installed_bin_path):
    installed_dir = os.path.dirname(str(installed_bin_path))
    path_dirs = [
        os.path.normpath(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p
    ]
    norm_installed_dir = os.path.normpath(installed_dir)

    if norm_installed_dir in path_dirs:
        print(f"  ✓ Directory {installed_dir} is already in your PATH.")
        return

    system = platform.system().lower()
    print("-" * 50)
    print(
        f"⚠️  To use 'emu-dev-cli' from any terminal, add its directory to your PATH:"
    )
    if system == "windows":
        print(f"\n  In PowerShell, run:")
        print(
            f'    [Environment]::SetEnvironmentVariable("Path", $env:Path + ";{installed_dir}", "User")'
        )
        print(f"\n  Or in Command Prompt (cmd), run:")
        print(f'    setx PATH "%PATH%;{installed_dir}"')
    else:
        shell_rc = "~/.bashrc"
        user_shell = os.environ.get("SHELL", "")
        if "zsh" in user_shell:
            shell_rc = "~/.zshrc"
        print(f"\n  Run the following command in your terminal:")
        print(
            f"    echo 'export PATH=\"{installed_dir}:$PATH\"' >> {shell_rc} && source {shell_rc}"
        )
    print("-" * 50)


from core.command import Command, CommandResult, bind_command
from core.context import ExecutionContext


class InstallCommand(Command):
    """Installs the global emu-dev-cli launcher, agent skills, and harness plugin."""

    name = "install"
    help = "Install emu-dev-cli global launcher and agent SKILL.md into user environment"

    def configure_parser(self, parser) -> None:
        parser.add_argument(
            "--path",
            type=str,
            default=None,
            help=
            "Destination executable path (defaults to ~/.android/bin/emu-dev-cli)",
        )
        from install.pstack_skills_preference import add_pstack_skills_argument
        add_pstack_skills_argument(parser)

    def execute(self, args, ctx: ExecutionContext) -> CommandResult:
        del ctx
        return run_install_cmd(args)


def register_parser(subparsers):
    cmd = InstallCommand()
    return cmd.register(subparsers)


def run_install_cmd(args) -> CommandResult:
    json_mode = getattr(args, "json", False)
    ident, ufs = resolve_session_user_fs()
    dest_path = getattr(args, "path", None) or detect_default_install_path(
        target_identity=ident, user_fs=ufs)

    built_bin = os.path.normpath(
        os.environ.get("EMU_DEV_CLI_LAUNCHER_EXE") or sys.argv[0]
    )
    if ".runfiles" in built_bin:
        built_bin = built_bin.split(".runfiles", 1)[0]
    if "emu-dev-cli-backend" in built_bin:
        candidate_cc_bin = built_bin.replace("emu-dev-cli-backend", "emu-dev-cli")
        if os.path.exists(candidate_cc_bin):
            built_bin = candidate_cc_bin

    final_installed = None
    try:
        install_launcher_wrapper(
            built_bin,
            dest_path,
            target_identity=ident,
            user_fs=ufs,
            refresh_plugin=False,
        )
        final_installed = dest_path
    except PermissionError:
        if install_launcher_with_sudo(built_bin,
                                      dest_path,
                                      target_identity=ident,
                                      user_fs=ufs):
            final_installed = dest_path
        else:
            fallback = get_fallback_install_path(target_identity=ident)
            install_launcher_wrapper(
                built_bin,
                fallback,
                target_identity=ident,
                user_fs=ufs,
                refresh_plugin=False,
            )
            final_installed = fallback

    from install.pstack_skills_preference import persist_pstack_skills_if_explicit

    pstack_skills = getattr(args, "pstack_skills", None)
    reconciled = reconcile_agent_assets(
        str(final_installed or dest_path),
        release_dir=get_release_package_directory(final_installed or dest_path,
                                                  target_identity=ident),
        target_identity=ident,
        user_fs=ufs,
        **({"pstack_skills": pstack_skills} if pstack_skills is not None else {}),
    )
    skill_files = reconciled["skill_files"]
    harness_report = reconciled["harness_plugin"]
    plugin_installed = bool(harness_report.get("installed"))
    persist_pstack_skills_if_explicit(
        harness_report, pstack_skills, user_fs=ufs, home_dir=ident.home_dir
    )

    cleanup_reports = {}
    all_sources = get_all_source_directories(home_dir=ident.home_dir)
    for entry in all_sources:
        s_path = entry.get("path") if isinstance(entry, dict) else entry
        if s_path and os.path.isdir(s_path):
            cleanup_reports[s_path] = cleanup_legacy_workspace_files(
                s_path, quiet=json_mode
            )

    if not plugin_installed:
        plugin_err = harness_report.get(
            "error", "Failed to install aemu-harness plugin.")
        result = print_result(
            {
                "status": "error",
                "action": "install",
                "summary":
                    ("Installed emu_dev_cli release package, but failed to "
                     f"install aemu-harness plugin: {plugin_err}"),
                "error_message": plugin_err,
                "exit_code": 1,
                "launcher_path": str(final_installed),
                "skill_files": skill_files,
                "harness_plugin": harness_report,
                "legacy_cleanup": cleanup_reports,
            },
            json_mode=json_mode,
            is_error=True,
        )
        if final_installed and not json_mode:
            print_path_instructions(final_installed)
        return result

    result = print_result(
        {
            "status":
                "success",
            "action":
                "install",
            "summary":
                "Successfully installed emu_dev_cli compiled release package, skills, and aemu-harness plugin",
            "launcher_path":
                str(final_installed),
            "skill_files":
                skill_files,
            "harness_plugin":
                harness_report,
            "legacy_cleanup":
                cleanup_reports,
        },
        json_mode=json_mode,
    )

    if final_installed and not json_mode:
        print_path_instructions(final_installed)
    return result
