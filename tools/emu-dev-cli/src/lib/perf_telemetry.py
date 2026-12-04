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

"""Cross-platform Host & Guest telemetry collectors and profilers for emulator binaries.

Supports Linux (KVM), macOS (HVF), and Windows (WHPX/AEHD) via:
  1. Host /proc/<pid> (with per-vCPU guest_time/stime/utime split) + psutil cross-platform fallback
  2. Linux /sys/kernel/debug/kvm/<pid>-*/ hardware VM-exit counters (when readable)
  3. Universal Android guest /proc/interrupts & /proc/vmstat hypervisor boundary counters
  4. Linux perf stat / perf record and macOS sample call-stack profilers
"""

import glob
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional

from core.process import SubprocessRunner
from lib.perf_telemetry_proc import (
    ProcSnapshot,
    WorkloadTelemetry,
    cmdline_matches_port,
    get_clk_tck,
    compute_proc_telemetry,
    find_emulator_pid_in_procfs,
    take_procfs_snapshot,
)

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore

logger = logging.getLogger(__name__)

KVM_DEBUGFS_COUNTERS = (
    "exits",
    "mmio_exits",
    "io_exits",
    "signal_exits",
    "notify_window_exits",
    "pf_fixed",
    "pf_guest",
    "tdp_page_faults",
    "tlb_flush",
    "remote_tlb_flush",
    "remote_tlb_flush_requests",
    "irq_exits",
    "irq_injections",
    "irq_window_exits",
    "halt_exits",
    "halt_successful_poll",
    "halt_wakeup",
    "insn_emulation",
    "hypercalls",
)


def _take_psutil_snapshot(pid: int) -> Optional[ProcSnapshot]:
    """Cross-platform host process snapshot via psutil (macOS, Windows, and Linux fallback)."""
    if psutil is None:
        return None
    try:
        proc = psutil.Process(pid)
        now = time.perf_counter()
        hz = get_clk_tck()
        cpu_t = proc.cpu_times()
        utime_ticks = int(getattr(cpu_t, "user", 0.0) * hz)
        stime_ticks = int(getattr(cpu_t, "system", 0.0) * hz)

        mem = proc.memory_info()
        rss_mib = round(getattr(mem, "rss", 0) / (1024.0 * 1024.0), 2)
        peak_bytes = getattr(mem, "peak_wset", 0) or getattr(mem, "rss", 0)
        peak_rss_mib = round(peak_bytes / (1024.0 * 1024.0), 2)

        vol_ctx = 0
        invol_ctx = 0
        try:
            ctx = proc.num_ctx_switches()
            vol_ctx = int(getattr(ctx, "voluntary", 0))
            invol_ctx = int(getattr(ctx, "involuntary", 0))
        except Exception as exc:
            logging.getLogger(__name__).debug("Ignored error in _take_psutil_snapshot: %s", exc)

        thread_ticks: Dict[str, int] = {}
        try:
            for th in proc.threads():
                t_ticks = int((th.user_time + th.system_time) * hz)
                t_name = "qemu-main" if th.id == pid else f"tid-{th.id}"
                thread_ticks[t_name] = thread_ticks.get(t_name, 0) + t_ticks
        except Exception as exc:
            logging.getLogger(__name__).debug("Ignored error in _take_psutil_snapshot: %s", exc)

        return ProcSnapshot(
            pid=pid,
            timestamp=now,
            utime_ticks=utime_ticks,
            stime_ticks=stime_ticks,
            rss_mib=rss_mib,
            peak_rss_mib=peak_rss_mib,
            voluntary_ctxt_switches=vol_ctx,
            nonvoluntary_ctxt_switches=invol_ctx,
            thread_ticks=thread_ticks,
        )
    except Exception as e:
        logger.debug("psutil snapshot failed for pid %s: %s", pid, e)
        return None


def take_proc_snapshot(pid: int, proc_root: str = "/proc") -> Optional[ProcSnapshot]:
    """Captures a point-in-time CPU, thread, vCPU split, and RSS snapshot of `pid`."""
    stat_path = os.path.join(proc_root, str(pid), "stat")
    if not os.path.exists(stat_path):
        if proc_root == "/proc":
            return _take_psutil_snapshot(pid)
        return None
    return take_procfs_snapshot(pid, proc_root=proc_root)


def take_kvm_debugfs_snapshot(
    pid: int, kvm_debugfs_root: str = "/sys/kernel/debug/kvm"
) -> Dict[str, int]:
    """Reads per-VM hardware exit counters from /sys/kernel/debug/kvm/<pid>-*/ when accessible."""
    counters: Dict[str, int] = {}
    if not os.path.isdir(kvm_debugfs_root):
        return counters
    try:
        vm_dirs = glob.glob(os.path.join(kvm_debugfs_root, f"{pid}-*"))
        for vm_dir in vm_dirs:
            if not os.path.isdir(vm_dir):
                continue
            for key in KVM_DEBUGFS_COUNTERS:
                fpath = os.path.join(vm_dir, key)
                if not os.path.isfile(fpath):
                    continue
                try:
                    with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                        val_str = f.read().strip()
                    if val_str.lstrip("-").isdigit():
                        counters[key] = counters.get(key, 0) + int(val_str)
                except OSError as exc:
                    logging.getLogger(__name__).debug("Ignored error in take_kvm_debugfs_snapshot: %s", exc)
                    continue
    except OSError as exc:
        logging.getLogger(__name__).debug("Ignored error in take_kvm_debugfs_snapshot: %s", exc)
    return counters


def _compute_positive_deltas(
    before: Optional[Dict[str, int]], after: Optional[Dict[str, int]]
) -> Dict[str, int]:
    """Computes positive counter deltas between two counter snapshots."""
    if not before or not after:
        return {}
    return {
        k: after_val - before.get(k, 0)
        for k, after_val in after.items()
        if after_val - before.get(k, 0) > 0
    }


def compute_kvm_exit_deltas(
    before: Optional[Dict[str, int]], after: Optional[Dict[str, int]]
) -> Dict[str, int]:
    """Computes non-zero deltas between two KVM debugfs snapshots."""
    return _compute_positive_deltas(before, after)


def parse_guest_proc_interrupts(text: str) -> Dict[str, int]:
    """Parses guest Android /proc/interrupts into categorized hypervisor IRQ totals.

    Works identically across x86_64 (KVM/WHPX) and arm64 (HVF) guests.
    """
    totals: Dict[str, int] = {
        "virtio_input_irqs": 0,
        "virtio_blk_irqs": 0,
        "virtio_gpu_irqs": 0,
        "virtio_vsock_irqs": 0,
        "virtio_total_irqs": 0,
        "timer_irqs": 0,
        "reschedule_ipis": 0,
        "tlb_shootdowns": 0,
        "total_irqs": 0,
    }
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        prefix, rest = line.split(":", 1)
        irq_id = prefix.strip().upper()
        tokens = rest.split()
        row_sum = 0
        desc_tokens: List[str] = []
        for idx, tok in enumerate(tokens):
            if tok.isdigit():
                row_sum += int(tok)
            else:
                desc_tokens = tokens[idx:]
                break
        if row_sum <= 0:
            continue

        desc = " ".join(desc_tokens).lower()
        totals["total_irqs"] += row_sum

        if irq_id == "LOC" or "arch_timer" in desc or "hrtimer" in desc:
            totals["timer_irqs"] += row_sum
        elif irq_id in ("RES", "CAL") or irq_id.startswith("IPI") or "rescheduling" in desc:
            totals["reschedule_ipis"] += row_sum
        elif irq_id == "TLB" or "tlb" in desc:
            totals["tlb_shootdowns"] += row_sum

        if "virtio" in desc or "goldfish" in desc:
            totals["virtio_total_irqs"] += row_sum
            if "input" in desc:
                totals["virtio_input_irqs"] += row_sum
            elif "req" in desc or "blk" in desc:
                totals["virtio_blk_irqs"] += row_sum
            elif "control" in desc or "cursor" in desc or "gpu" in desc:
                totals["virtio_gpu_irqs"] += row_sum
            elif "vsock" in desc or "vmw_vsock" in desc or "-rx" in desc or "-tx" in desc:
                totals["virtio_vsock_irqs"] += row_sum

    return totals


def parse_guest_proc_vmstat(text: str) -> Dict[str, int]:
    """Extracts page fault and swap/paging counters from guest /proc/vmstat."""
    keys = ("pgfault", "pgmajfault", "pgpgin", "pgpgout")
    out: Dict[str, int] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[0] in keys and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def take_guest_hypervisor_snapshot(
    adb_fn: Optional[Callable[[List[str], float], subprocess.CompletedProcess]]
) -> Dict[str, int]:
    """Snapshots guest /proc/interrupts and /proc/vmstat via adb shell."""
    if adb_fn is None:
        return {}
    combined: Dict[str, int] = {}
    try:
        res_irq = adb_fn(["shell", "cat /proc/interrupts"], 5.0)
        if res_irq.returncode == 0 and res_irq.stdout:
            combined.update(parse_guest_proc_interrupts(res_irq.stdout))
        res_vm = adb_fn(["shell", "cat /proc/vmstat"], 5.0)
        if res_vm.returncode == 0 and res_vm.stdout:
            combined.update(parse_guest_proc_vmstat(res_vm.stdout))
    except Exception as e:
        logger.debug("Guest hypervisor snapshot warning: %s", e)
    return combined


def compute_guest_hypervisor_deltas(
    before: Optional[Dict[str, int]], after: Optional[Dict[str, int]]
) -> Dict[str, int]:
    """Computes positive counter deltas between two guest hypervisor snapshots."""
    return _compute_positive_deltas(before, after)


def is_nested_virtualization(proc_root: str = "/proc") -> bool:
    """Detects whether the current Linux host is itself running inside a hypervisor (L1 VM)."""
    cpuinfo_path = os.path.join(proc_root, "cpuinfo")
    if os.path.isfile(cpuinfo_path):
        try:
            with open(cpuinfo_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            if re.search(r"^flags\s*:.*\bhypervisor\b", content, re.MULTILINE):
                return True
        except OSError as exc:
            logging.getLogger(__name__).debug("Ignored error in is_nested_virtualization: %s", exc)
    return False


def _find_emulator_pid_via_psutil(port_str: Optional[str]) -> Optional[int]:
    if psutil is None or port_str == "":
        return None
    try:
        ps_candidates: List[int] = []
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            name = (proc.info.get("name") or "").lower()
            cmdline = proc.info.get("cmdline") or []
            cmd_joined = " ".join(cmdline)
            if "qemu-system" not in name and "qemu-system" not in cmd_joined:
                continue
            if port_str is None:
                ps_candidates.append(int(proc.info["pid"]))
            elif cmdline_matches_port(cmd_joined, port_str):
                return int(proc.info["pid"])
        if ps_candidates:
            return sorted(ps_candidates)[-1]
    except Exception as exc:
        logging.getLogger(__name__).debug("Ignored error in find_emulator_pid: %s", exc)
    return None


def _find_emulator_pid_via_pgrep(port_str: Optional[str]) -> Optional[int]:
    if port_str == "":
        return None
    if port_str is not None:
        esc = re.escape(port_str)
        adb_alt = f"|host_port={int(port_str) + 1}" if port_str.isdigit() else ""
        pgrep_pattern = (
            f"qemu-system.*(-port[s]? {esc}|tcp:{esc}|host_port={esc}{adb_alt})([^0-9]|$)"
        )
    else:
        pgrep_pattern = "qemu-system"
    try:
        res = SubprocessRunner().run(["pgrep", "-f", pgrep_pattern], check=False)
        pids = [int(ln.strip()) for ln in res.stdout.splitlines() if ln.strip().isdigit()]
        if pids:
            return pids[-1]
    except Exception as exc:
        logging.getLogger(__name__).debug("Ignored error in find_emulator_pid: %s", exc)
    return None


def find_emulator_pid(
    serial: Optional[str] = None, proc_root: str = "/proc"
) -> Optional[int]:
    """Locates the running `qemu-system-*` host PID for an ADB serial across Linux, macOS, and Windows.

    When `serial` specifies a port, only processes whose command line explicitly matches that
    port are returned; unrelated `qemu-system` instances on the host are never returned.
    """
    port_str = (
        serial.split("-", 1)[1] if serial and serial.startswith("emulator-") else None
    )
    if port_str == "":
        return None
    proc_pid = find_emulator_pid_in_procfs(port_str, proc_root)
    if proc_pid is not None:
        return proc_pid
    if proc_root == "/proc":
        ps_pid = _find_emulator_pid_via_psutil(port_str)
        if ps_pid is not None:
            return ps_pid
    if not os.path.isdir(proc_root):
        return _find_emulator_pid_via_pgrep(port_str)
    return None


def sample_host_cpu_pct(pid: int, window_sec: float = 1.0) -> float:
    """Samples host CPU% of `pid` over `window_sec` across Linux, macOS, and Windows."""
    s1 = take_proc_snapshot(pid)
    if s1 is not None:
        time.sleep(max(0.1, window_sec))
        s2 = take_proc_snapshot(pid)
        if s2 is not None:
            return compute_proc_telemetry(s1, s2).host_cpu_pct

    try:
        res = SubprocessRunner().run(
            ["ps", "-p", str(pid), "-o", "%cpu"],
            check=False,
        )
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if len(lines) >= 2:
            return float(lines[1])
    except Exception as exc:
        logging.getLogger(__name__).debug("Ignored error in sample_host_cpu_pct: %s", exc)
    return 0.0


def parse_perf_stat_output(stderr_text: str) -> Dict[str, float]:
    """Parses `perf stat` output into a structured dictionary of hardware/OS counters."""
    metrics: Dict[str, float] = {}
    for line in stderr_text.splitlines():
        line_clean = line.strip()
        if not line_clean or line_clean.startswith("#"):
            continue
        m = re.match(
            r"^([\d,]+(?:\.\d+)?)\s+(?:[a-zA-Z]+\s+)?([a-zA-Z0-9_:-]+)",
            line_clean,
        )
        if m:
            val_str = m.group(1).replace(",", "")
            event_name = m.group(2).lower()
            try:
                val = float(val_str)
                metrics[event_name] = val
            except ValueError as exc:
                logging.getLogger(__name__).debug("Ignored error in parse_perf_stat_output: %s", exc)
        m_ipc = re.search(r"#\s*([\d.]+)\s+insn per cycle", line_clean)
        if m_ipc:
            try:
                metrics["ipc"] = float(m_ipc.group(1))
            except ValueError as exc:
                logging.getLogger(__name__).debug("Ignored error in parse_perf_stat_output: %s", exc)

    if (
        "ipc" not in metrics
        and metrics.get("cycles", 0) > 0
        and "instructions" in metrics
    ):
        metrics["ipc"] = round(
            metrics["instructions"] / metrics["cycles"], 3
        )
    return metrics


def parse_perf_report_stdio(
    report_text: str, top_n: int = 12
) -> List[Dict[str, Any]]:
    """Parses `perf report --stdio --no-children` output into top symbol entries."""
    symbols: List[Dict[str, Any]] = []
    for line in report_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(
            r"^([\d.]+)%\s+(.+?)\s{2,}(\S+)\s+\[([.kHgu])\]\s+(.+)$", s
        )
        if m:
            overhead = float(m.group(1))
            comm = m.group(2).strip()
            dso = m.group(3)
            mode = m.group(4)
            sym = m.group(5).strip()
            symbols.append(
                {
                    "overhead_pct": overhead,
                    "command": comm,
                    "shared_object": dso,
                    "mode": "kernel" if mode == "k" else "user",
                    "symbol": sym,
                }
            )
            if len(symbols) >= top_n:
                break
    return symbols


class WorkloadProfilerSession:
    """Context manager that attaches host & guest profilers around a workload."""

    def __init__(
        self,
        pid: Optional[int],
        profiles: Optional[List[str]] = None,
        perfetto_trace_path: Optional[str] = None,
        adb_fn: Optional[Callable[[List[str], float], subprocess.CompletedProcess]] = None,
    ):
        self.pid = pid
        self.profiles = [p.strip().lower() for p in (profiles or ["proc"]) if p]
        self.perfetto_trace_path = perfetto_trace_path
        self.adb_fn = adb_fn
        self.before_snap: Optional[ProcSnapshot] = None
        self.after_snap: Optional[ProcSnapshot] = None
        self.before_kvm: Dict[str, int] = {}
        self.after_kvm: Dict[str, int] = {}
        self.before_guest_irqs: Dict[str, int] = {}
        self.after_guest_irqs: Dict[str, int] = {}
        self._perf_proc: Optional[subprocess.Popen] = None
        self._perf_data_file: Optional[str] = None
        self._perf_mode: Optional[str] = None
        self.telemetry = WorkloadTelemetry()

    def __enter__(self) -> "WorkloadProfilerSession":
        if self.adb_fn is not None:
            self.before_guest_irqs = take_guest_hypervisor_snapshot(self.adb_fn)
        if self.pid:
            self.before_snap = take_proc_snapshot(self.pid)
            self.before_kvm = take_kvm_debugfs_snapshot(self.pid)
            perf_bin = shutil.which("perf")
            if perf_bin:
                if "perf-record" in self.profiles:
                    fd, self._perf_data_file = tempfile.mkstemp(
                        prefix="emu_perf_", suffix=".data"
                    )
                    os.close(fd)
                    self._perf_mode = "record"
                    self._perf_proc = subprocess.Popen(
                        [
                            perf_bin,
                            "record",
                            "-F",
                            "999",
                            "-g",
                            "-p",
                            str(self.pid),
                            "-o",
                            self._perf_data_file,
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                elif "perf-stat" in self.profiles:
                    self._perf_mode = "stat"
                    self._perf_proc = subprocess.Popen(
                        [
                            perf_bin,
                            "stat",
                            "-e",
                            "cycles,instructions,context-switches,cpu-migrations,page-faults",
                            "-p",
                            str(self.pid),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.pid:
            self.after_snap = take_proc_snapshot(self.pid)
            self.after_kvm = take_kvm_debugfs_snapshot(self.pid)
            self.telemetry = compute_proc_telemetry(
                self.before_snap, self.after_snap
            )
            self.telemetry.kvm_exits = compute_kvm_exit_deltas(
                self.before_kvm, self.after_kvm
            )

        if self.adb_fn is not None and self.before_guest_irqs:
            self.after_guest_irqs = take_guest_hypervisor_snapshot(self.adb_fn)
            self.telemetry.guest_irqs = compute_guest_hypervisor_deltas(
                self.before_guest_irqs, self.after_guest_irqs
            )

        if self._perf_proc is not None:
            try:
                import signal

                self._perf_proc.send_signal(signal.SIGINT)
                _, stderr_out = self._perf_proc.communicate(timeout=10.0)
                if self._perf_mode == "stat" and stderr_out:
                    self.telemetry.perf_stat = parse_perf_stat_output(stderr_out)
                elif (
                    self._perf_mode == "record"
                    and self._perf_data_file
                    and os.path.exists(self._perf_data_file)
                ):
                    perf_bin = shutil.which("perf") or "perf"
                    rep = SubprocessRunner().run(
                        [
                            perf_bin,
                            "report",
                            "--stdio",
                            "--no-children",
                            "-i",
                            self._perf_data_file,
                        ],
                        check=False,
                        timeout=15.0,
                    )
                    if rep.returncode == 0 and rep.stdout:
                        self.telemetry.top_symbols = parse_perf_report_stdio(
                            rep.stdout
                        )
            except Exception as e:
                logger.debug("Linux perf profiler collection warning: %s", e)
            finally:
                if self._perf_data_file and os.path.exists(self._perf_data_file):
                    try:
                        os.remove(self._perf_data_file)
                    except OSError as exc:
                        logging.getLogger(__name__).debug("Ignored error in __exit__: %s", exc)

        if self.perfetto_trace_path and os.path.isfile(self.perfetto_trace_path):
            self.telemetry.perfetto_slices = query_perfetto_top_slices(
                self.perfetto_trace_path
            )


def query_perfetto_top_slices(
    trace_path: str, top_n: int = 12
) -> List[Dict[str, Any]]:
    """Queries top slices by total wall duration and count if trace_processor_shell is available."""
    tp_bin = shutil.which("trace_processor_shell") or shutil.which(
        "trace_processor"
    )
    if not tp_bin or not os.path.isfile(trace_path):
        return []

    sql = (
        "SELECT name, COUNT(*) AS cnt, "
        "ROUND(SUM(dur) / 1e6, 2) AS total_ms, "
        "ROUND(AVG(dur) / 1e3, 2) AS avg_us "
        "FROM slice WHERE dur >= 0 "
        "GROUP BY name ORDER BY total_ms DESC "
        f"LIMIT {int(top_n)};"
    )
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".sql", delete=False, encoding="utf-8"
        ) as qf:
            qf.write(sql)
            q_path = qf.name
        try:
            res = SubprocessRunner().run(
                [tp_bin, "-q", q_path, trace_path],
                check=False,
                timeout=20.0,
            )
            if res.returncode != 0 or not res.stdout:
                return []
            lines = [
                ln.strip() for ln in res.stdout.splitlines() if ln.strip()
            ]
            if len(lines) < 2:
                return []
            slices: List[Dict[str, Any]] = []
            for row in lines[1:]:
                parts = [p.strip().strip('"') for p in row.split(",")]
                if len(parts) >= 4:
                    try:
                        slices.append(
                            {
                                "name": parts[0],
                                "count": int(parts[1]),
                                "total_ms": float(parts[2]),
                                "avg_us": float(parts[3]),
                            }
                        )
                    except ValueError as exc:
                        logging.getLogger(__name__).debug("Ignored error in query_perfetto_top_slices: %s", exc)
                        continue
            return slices
        finally:
            if os.path.exists(q_path):
                os.remove(q_path)
    except Exception as e:
        logger.debug("Perfetto trace_processor query failed: %s", e)
        return []
