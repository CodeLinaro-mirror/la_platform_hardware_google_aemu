import importlib.util
import logging
import os
from pathlib import Path
import platform
import shlex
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
    from install import env_setup as _env_setup
    from install import legacy_cleanup as _legacy_cleanup
    from install import sidecar_restart as _sidecar_restart
else:
    _env_setup = _load_install_sibling("env_setup")
    _legacy_cleanup = _load_install_sibling("legacy_cleanup")
    _sidecar_restart = _load_install_sibling("sidecar_restart")

if hasattr(_env_setup, "configure_user_fs_ops"):
    _env_setup.configure_user_fs_ops(
        resolve_session_user_fs=resolve_session_user_fs,
        resolve_target_user_identity=resolve_target_user_identity,
        ensure_managed_dir=ensure_managed_dir,
        collect_skill_candidates=collect_skill_candidates,
        read_first_skill_content=read_first_skill_content,
        safe_write_text=safe_write_text,
    )

cleanup_legacy_workspace_files = _legacy_cleanup.cleanup_legacy_workspace_files
_default_user_release_dir = _env_setup.default_user_release_dir
detect_default_install_path = _env_setup.detect_default_install_path
get_fallback_install_path = _env_setup.get_fallback_install_path
get_release_package_directory = _env_setup.get_release_package_directory
install_skill = _env_setup.install_skill
print_path_instructions = _env_setup.print_path_instructions
resolve_launcher_binary = _env_setup.resolve_launcher_binary
resolve_source_directory = _env_setup.resolve_source_directory



def copy_src_to_release_lib(src_dir,
                            release_lib_dir,
                            user_fs: UserHomeFs | None = None):
    """Copies python modules, workflows, docs, skills, and harness assets."""
    copy_src_tree_to_release_lib(src_dir,
                                 release_lib_dir,
                                 RELEASE_SRC_ASSET_EXTENSIONS,
                                 user_fs=user_fs)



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



def restart_running_harness_sidecars(
    plugin_dir: Path,
    proc_root: Path | None = None,
    kill_fn=None,
    popen_fn=None,
    sleep_fn=None,
    *,
    target_identity: TargetUserIdentity | None = None,
) -> list[int]:
    """Terminates running `aemu-harness` sidecars owned by `target_identity`."""
    ident = (
        target_identity
        if target_identity is not None
        else resolve_target_user_identity()
    )
    pid_filter = (
        (lambda root, pid: proc_pid_matches_uid(root, pid, ident.uid))
        if sys.platform != "win32"
        else None
    )
    return _sidecar_restart.restart_running_harness_sidecars(
        plugin_dir,
        proc_root=proc_root,
        kill_fn=kill_fn or os.kill,
        popen_fn=popen_fn or subprocess.Popen,
        sleep_fn=sleep_fn,
        pid_filter_fn=pid_filter,
        spawn_kwargs_fn=lambda env: ident.build_subprocess_kwargs(base_env=env),
    )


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

    built_bin = resolve_launcher_binary()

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
