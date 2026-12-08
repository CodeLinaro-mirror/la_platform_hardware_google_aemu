import logging
import hashlib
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


KNOWN_LEGACY_SHA256_HASHES = {
    "039593b114eb6962b9b2d2dcea8c2797479a86a83f9356dd93e2e92f6bc198fe",
    "0b6547a9bbeb8cef9e1ec35ba992a7d96cc52e4894686249b736e30f5ff94af8",
    "0dbf13a0a4e699dd2c3038d5a95b7c02dcc83cf6d8ce5d59b13cfec867a0e126",
    "0fbf5df48812d3ca053373ed2e5a6de331dbe13f2127e3df62d6435352ca6b2e",
    "12e1624b7918053de4b153e778ee9c853aadbeacc9f463e219dfc3a845f76f76",
    "15a41f4a7fdce422329296a7873013e27024da78f6299eeb4ca38b1da10a5bc6",
    "15cf3e1e44fcaa44209c2a90afa51ed580514a1cbc935a96be5c2fa1fa2676a1",
    "1c51afab08a1ac17ec57dea683b015fdb746be80d43aa9626cbe14e632acd6ee",
    "1cd0f2e6d12b56b5e127370a14af6b5bb3c1a45b3d616c72c242137b823279f7",
    "1dbf30ea81c68b9a12208e31122c9c4aa7095d4d71fcc45f4eb72fefe0f6b716",
    "1dd4de98152f7a0aab832b5d5b625c45e91fc9b5f87756a8ea44df3582af5b1d",
    "202ff5c44e3e6fb19195cfb8ca465e2e946500eb5c1c0b259be023baa212e0e6",
    "20d8c62ad7f5bda40327fecf83e592085e4e41f183b171461b6b9b1e6ecee0fe",
    "21bff47c5126e22c2b522e917112db009c89c1ac00a2d2eceda0feb86b5e6401",
    "248339b6c15e3cbd2d1c3380680a4dd68cd0c5fd3d2056717dfea2b544164fce",
    "24fb586ca1f588f6029c0b11bd518e4321b9ec26d634a5edbe7119f8bb8a112f",
    "2ba6741a68bb0c0a3e29223053643820a9c14e697c9dfa201a4974d197fd0107",
    "2c05b575cb74a29ec59ec9339022ed19864ea4f1ea3f184f3799785813231f96",
    "2cde50002a6440b0317397c11675f0918762474791c88e055609894c3e523083",
    "2d136db98473b4803be8193ee6b82c2956cdda6ff391271267a62483b468e025",
    "2f595493a8031e27268a605ba54dd0532f7a0afd04e5e7395235c20470f112e2",
    "318c5a97b1053b5cebd8f6da1b346ecb200ca901fa219d27e16b6f740168dc2d",
    "3277a0f27bc5def8d77fee64f13cf33a4b1bdcfe1729e345547cd99249b732df",
    "32c7bbc8697bc99ebd5adb3758dd2bec8fd2ca84d488b3294cb6c97b558c9f26",
    "32f2b5d4d7e55b34bc92deb7aeb20a53ed1a806b5b54b6c2d23846e9876c7db8",
    "37f6ed4686431f8bb1d00f8acd1210f0e29965244d95442d314c0535d260a854",
    "3c73618f53b51532d9affc9a6979ea3934168236bc5fda83f49661cc097c18ab",
    "3f4b3a3942eaaafdd713f9b5f0bc5fc61fa6ba4cedd5bf1e7afa166e6748a30e",
    "3ff75febf9a9b7954a60b6b28603c6226256261b102a58edb827b595aa6b0df3",
    "43f961e2cec9b63b8f915c704dc878b5384ba533980efaf0ac99d648fc3f8c59",
    "4b2f010935d4106920b554d635368fbb5efa1ce918cf43f1b6e53a0ed00d9215",
    "50788dfba17bcff36bba1c37463e301e39086ec007cbc1a68960c436cd7e041d",
    "52c77970fb55bbb0cbabe2a80bed24d2e624cdce6f35d95626150c424600097b",
    "539fc2d8971bbeac1fc6303159c3b7c3f0b99920b15224f68530a4d923ff31bd",
    "53bd531fc023d012bab2896cec0f5a7cc196ded310c56fdbcd2a7268957dc9e5",
    "5618f45145a44fa57d322648be4d2b92ec405e936388b325e717ca156520e1c9",
    "56e8ac6b17c76b564c4fbfccd55fbd10b3118b79a2eda9d3c60a9ee97d90c381",
    "5792725e99ad6c6e0652615203f4359dbf181277a42c82ecdb47351bd13fa058",
    "591e7d66c6eef15b51453799f6cd58433d1508a09f50482c4d2697a19419732a",
    "5d9113acdc30548907d25c7d61e0bf20f9370b6b5720c6d70c05fd0f2597e411",
    "6236d508072c073a51bf0b718b95dfa08d4442af0f33721be673331391cffefd",
    "62638355d74a7b915c8dc2f06e5173beb0d977691949aadb1a4c0fcdec278eb1",
    "64ad7818dd26b4bb6ff7d5e2d0a87d28a1faf43c9d9e99d21da0926a2139d924",
    "65a92a8af497a3403ae85cf8235e953408b6b8386ed85193d8fb0cd29a4c7147",
    "67477f224f70106b28aadb6492961f3fb82ebb066f44852f2e871d31edfe819c",
    "681cd44763e4e1ca0f72422d1371f78088f0f5caad24f19da9dcd96d7abfda6a",
    "6d1576fddce043bf07dcdc3b8155f1b532a048e519883136eba53d71df09964d",
    "70ccf7cfa34cf53d02add54cd50290310222e30a8aefc7c58b30abeb7acb858f",
    "757f98c4698b2b9416e82cda5777e7f49202d24e86bcc1d4a5ee9e116453bd8c",
    "76db67f2080b57e2f3a3d9412a4f55dff8952c3e0507e7bf2c104a9830c63da9",
    "7785817c66eed44d0b8e655cdf190ba9d289c449f543cd2c33391337e9e99d2a",
    "780dbb42cd5ee9f46937639e35f6c524ecebbdaffe31f48f0b5a0d9f0587d519",
    "7849de938355ee41a8be91fbc175d2d2756a1a3dedb4ba21363bdddd3ad43f91",
    "7b3be37bf646d5303a8ba9469cced548205a6d4ec4b6158e856998c0ae60fe1f",
    "7f55a8569b26f5580c2631526506b94cc84daabca17f7531bb38df69d7a657b2",
    "7fdd8cbf9cd6b92fceda253376b22287c2ecb320729bc87cb309c53b8df0485e",
    "839626d138cc6809464dff4d34a2c781b685c6c11d442515507e4ab50afd2e21",
    "8469566f00962c476a664406e34b61e3c412b271a13d6b97564e27527e20037c",
    "881242b7315aa98df03351c414c4e57a72c8b7423a1e43aa3b309daaf896c6f4",
    "8aab0d21a8943a9c60da1a6eff3b24ddeaa7a20e1b1b9a29ec82169737e00bcb",
    "8fdbc9d65663d0b1181207dcef4d1a65f7599324f354892dd98dd9c3de530875",
    "93b812adffee7208434232067e5f356f11e81dd51b8e9ca7b766ca6fccb9c0b7",
    "9af3a0aa3411f0b6b9a9f68297c8fc561fef83de452ff20ae212c8047ceda19c",
    "9ce85443081414ae19a79fa45492d399f0e9eb2a9aad8e008bdd7ee0026565c3",
    "a13680de14cfc773d3d28b32ade72403bf872168438aa0e320d5d62b3be08829",
    "a4c07951003923a492060d324ed76fb2bf756748b8cb90c2b3f0cb3ae5fbf3d9",
    "a59ebe1ddcd106ed2b35dc013baa00dc6dd12ecc96e768aedd00e70956ba6403",
    "a9fe1dde15c5528652c1158c632fac015461ed95a99a8e2c7d3aa2469132e9cc",
    "b1648ec8bf312ab051eae2af03b69cf41c27512d9b8b3054533761becc204639",
    "b3dd10c1c05892e7a9e1c146c42773d812336dd802a997316630749ddff10dba",
    "b7068ae99aa9d3b0c34cf2f064d2d24a67f375d566c57d73442a6602868e2aa9",
    "c3cd082ba8f88217eba963ec46397f57173bfb67383a38db9651276ab5323202",
    "c86f31763c1605ea403d426b0bb9b2f7c118c4c5ac41a284d5e2307cf0bc404a",
    "ce5e238cc1fbb2e2462f14f1e7befc38857f814e995509e9ff88fb6bbc42a058",
    "d20e3384ea7ebd5a107db9996d33b5c4152ac214b783b6c5bb0b09966b2feba5",
    "d2af1f1ceaea8a6e4efe65151ab8282e8cb48a44637adcb6331f83eb2071ec93",
    "d561df41cbcb4ff1ef8cf4b97926094408dc6bc38e51716fbf4458b4c1be2ea8",
    "de2f440a13c899678facd35ef30c20bcbed710bbf382d7b0e69b1811c57aeb79",
    "de42047230582e60318c821d19e307bd14e25b0153ad5c686535296c0f48ca62",
    "ded59d630c441549e6ee394a66ed86e27cb9661c34fd1f375a552ae575ccea2f",
    "df275934106035199c56c3af4a7e742f89cbd76fafef58206d16245ccfee980d",
    "e1b2ff70b648e8f654b95c396abe63c13c3f28dcf99189b64ae47246f9991049",
    "e2911262ddb4fa061ef60a9079ead16063828b88949460a5e44ea2c69ec24654",
    "e50b96cd780cf7d37d8bad93206e9a2c81b1afb83bfc2364486a50174cbe6745",
    "e8929c7102629ae3407a20f32a61cd63799b46c8cf745eb1bdfea0ebb8454801",
    "eac05c74155c5637c22178f680e4da9ea6e2ba38154bd35f92edea1153bb9988",
    "edf0ee5528d397c7ef2547adefedbce29c740998915c99f3ee9de5fa65d44af3",
    "ee629a7a33c834f24cb9c6c2faa806a42c25966f80b95de31268b448e22b45d2",
    "f00c73cd43a1745d4908fcbbb5e49c6abf863a3a3d18019c7de555b7a94c8898",
    "f07871f32de96e177263f0e5d4de2b3ff1e2866e6b506d8ead5f59f7bc8bdb26",
    "f19a0d8751fb575bf8884f29acb95ccc0f63de0e77568e1ad530dc708cbc1aa6",
    "f87e4106bda194ebed97df24acfb3f8174079e0ed2d46b003fd1506896caecae",
    "fbe178b31756f6da4006ac7a4e459b52cf608d432d581e9000267863357ae566",
    "fbe1c0c79f3e129d0053334f84ad862588e2cdf29c68f4e1dd1b6f71f0ade9a7",
    "fd58d91aded6938235d108cd2ee5e6c1f6f5209296750ba5b252b7221f7946cb",
}


def _compute_file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def collect_legacy_sha256_hashes(source_root: Path) -> set[str]:
    """Collects SHA-256 hashes of known legacy setup_agents.py files."""
    hashes = set(KNOWN_LEGACY_SHA256_HASHES)
    template_paths = [
        source_root / "hardware" / "google" / "aemu" / "agents",
        source_root / "hardware" / "google" / "aemu" / "tools" / "emu-dev-cli" / "AGENTS.md",
        source_root / "hardware" / "generic" / "goldfish" / "agents" / ".gemini",
        source_root / "hardware" / "generic" / "goldfish" / "agents" / "skills",
        source_root / "external" / "qemu" / "android" / "agents",
    ]
    for tp in template_paths:
        if not tp.exists():
            continue
        if tp.is_file():
            digest = _compute_file_sha256(tp)
            if digest:
                hashes.add(digest)
        elif tp.is_dir():
            for root_dir, _, files in os.walk(tp):
                for fname in files:
                    fpath = Path(root_dir) / fname
                    digest = _compute_file_sha256(fpath)
                    if digest:
                        hashes.add(digest)

    # Also include generated aemu_policy.toml combinations
    policies_dir = (
        source_root / "hardware" / "google" / "aemu" / "agents" / ".gemini" / "policies"
    )
    if policies_dir.is_dir():
        tool_combos = [
            ["bazel"],
            ["cmake", "make", "python3", "python"],
            ["bazel", "cmake", "make", "python3", "python"],
        ]
        for toml_file in policies_dir.glob("*.toml"):
            try:
                base_text = toml_file.read_text(encoding="utf-8")
            except OSError as exc:
                logging.getLogger(__name__).debug("Ignored error in collect_legacy_sha256_hashes: %s", exc)
                continue
            hashes.add(hashlib.sha256(base_text.encode("utf-8")).hexdigest())
            for combo in tool_combos:
                modified_text = base_text
                for tool in combo:
                    if f'commandPrefix = ["{tool} "]' not in modified_text:
                        modified_text += (
                            f'\n[[rule]]\ntoolName = "run_shell_command"\n'
                            f'commandPrefix = ["{tool} "]\ndecision = "allow"\n'
                            f'priority = 100\n'
                        )
                hashes.add(hashlib.sha256(modified_text.encode("utf-8")).hexdigest())

    return hashes


def cleanup_legacy_workspace_files(source_dir: str | Path, quiet: bool = False) -> dict:
    """
    Removes legacy workspace root files (AGENTS.md and .gemini/*) installed by
    older versions of setup_agents.py ONLY if their SHA-256 matches known legacy
    templates, preserving any user-created or modified files.
    """
    source_root = Path(source_dir).resolve()
    known_hashes = collect_legacy_sha256_hashes(source_root)

    removed_files = []
    kept_files = []

    candidates = []
    agents_md = source_root / "AGENTS.md"
    if agents_md.exists() or agents_md.is_symlink():
        candidates.append(agents_md)

    gemini_dir = source_root / ".gemini"
    if gemini_dir.exists() and gemini_dir.is_dir() and not gemini_dir.is_symlink():
        for root_dir, _, files in os.walk(gemini_dir, followlinks=False):
            for fname in sorted(files):
                candidates.append(Path(root_dir) / fname)

    for file_path in candidates:
        rel_str = file_path.relative_to(source_root).as_posix()
        if file_path.is_symlink():
            try:
                file_path.unlink()
                removed_files.append(rel_str)
                if not quiet:
                    print(f"  - Removed legacy symlink: {rel_str}")
            except OSError:
                kept_files.append(rel_str)
            continue

        digest = _compute_file_sha256(file_path)
        if digest and digest in known_hashes:
            try:
                file_path.unlink()
                removed_files.append(rel_str)
                if not quiet:
                    print(f"  - Removed legacy workspace file: {rel_str}")
            except OSError:
                kept_files.append(rel_str)
        else:
            kept_files.append(rel_str)
            if not quiet:
                print(
                    f"  ! Keeping customized file: {rel_str} (SHA-256 does not match legacy template)"
                )

    # Prune empty directories under .gemini (bottom-up)
    if gemini_dir.exists() and gemini_dir.is_dir() and not gemini_dir.is_symlink():
        for root_dir, dirnames, _ in os.walk(gemini_dir, topdown=False, followlinks=False):
            for dname in dirnames:
                dpath = Path(root_dir) / dname
                try:
                    if dpath.is_dir() and not dpath.is_symlink() and not any(dpath.iterdir()):
                        dpath.rmdir()
                except OSError as exc:
                    logging.getLogger(__name__).debug("Ignored error in cleanup_legacy_workspace_files: %s", exc)
        try:
            if not any(gemini_dir.iterdir()):
                gemini_dir.rmdir()
                if not quiet and removed_files:
                    print("  - Removed empty legacy .gemini directory")
        except OSError as exc:
            logging.getLogger(__name__).debug("Ignored error in cleanup_legacy_workspace_files: %s", exc)

    return {
        "removed_files": removed_files,
        "kept_files": kept_files,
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
