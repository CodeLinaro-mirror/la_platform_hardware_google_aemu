"""Tests for Python I/O hardening, child process cleanup, and summary saving."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import emulator_resource_monitor as erm
from emulator_resource_monitor import run_cmd as _REAL_RUN_CMD
import test_support


class TestPythonIoHardening(test_support.MockedCmdTestCase):

    def test_save_summary_outcome_paths_errors_and_quiet_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_data = {
                'start_time': 1000.0,
                'start_time_monotonic': 0.0,
                'iterations': 1,
                'hardware_specs': 'Mock Specs',
                'host_cpu_iterations': 1,
                'host_cpu_sum': 15.0,
                'host_cpu_max': 15.0,
                'host_ram_iterations': 1,
                'host_ram_sum': 40.0,
                'host_ram_max': 40.0,
                'netsim_cpu_iterations': 0,
                'netsim_cpu_sum': 0.0,
                'netsim_cpu_max': 0.0,
                'netsim_ram_iterations': 0,
                'netsim_ram_sum': 0.0,
                'netsim_ram_max': 0.0,
                'emulators': {},
                'time_series': [{
                    'time': 1.0,
                    'host_cpu': 15.0,
                    'host_ram': 40.0,
                }],
            }
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                outcome = erm.save_summary(summary_data,
                                           1005.0,
                                           save_csv=True,
                                           save_txt=True,
                                           out_dir=tmp,
                                           print_console=False,
                                           print_status_lines=False)
            self.assertEqual(buf.getvalue(), '')
            self.assertIsNotNone(outcome.txt_path)
            self.assertTrue(os.path.isfile(outcome.txt_path))
            self.assertIsNotNone(outcome.csv_path)
            self.assertTrue(os.path.isfile(outcome.csv_path))
            self.assertEqual(outcome.errors, ())

            blocker = os.path.join(tmp, 'blocker')
            with open(blocker, 'w', encoding='utf-8') as f:
                f.write('x')
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                bad = erm.save_summary(summary_data,
                                       1005.0,
                                       save_csv=True,
                                       save_txt=True,
                                       out_dir=blocker,
                                       print_console=False,
                                       print_status_lines=False)
            self.assertIsNone(bad.txt_path)
            self.assertIsNone(bad.csv_path)
            self.assertEqual(len(bad.errors), 2)
            self.assertIn(erm._SAVE_REMEDIATION_HINT, bad.errors[0])
            self.assertIn(erm._SAVE_REMEDIATION_HINT, bad.errors[1])
            stderr_text = err_buf.getvalue()
            for err_msg in bad.errors:
                self.assertIn(err_msg, stderr_text)

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX pwd fallback')
    def test_expand_tilde_path_unset_home_delegates_to_expanduser(self):
        env = {k: v for k, v in os.environ.items() if k != 'HOME'}
        with patch.dict(os.environ, env, clear=True):
            expanded = erm._expand_tilde_path('~/runs')
        expected = os.path.join(os.path.expanduser('~'), 'runs')
        self.assertEqual(expanded, expected)
        self.assertFalse(expanded.startswith('~'))

    def test_run_cmd_timeout_marks_cmd_output_timed_out(self):

        class _TimeoutPopen:

            def __init__(self, *_a, **_kw):
                self.killed = False

            def poll(self):
                return 0 if self.killed else None

            def communicate(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd=['adb'],
                                                    timeout=timeout,
                                                    output='partial stdout')
                return ('', '')

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                return -9

        self.addCleanup(erm._reset_child_proc_shutdown)
        erm._reset_child_proc_shutdown()
        with patch.object(erm.subprocess, 'Popen', _TimeoutPopen):
            out = _REAL_RUN_CMD(['echo', 'hi'], timeout=1)
        self.assertIsInstance(out, str)
        self.assertEqual(out, 'partial stdout')
        self.assertTrue(getattr(out, 'timed_out', False))

    def test_terminate_active_child_procs_kills_live_worker_subprocess(self):
        # Always reset process-global shutdown state even on assertion failure.
        self.addCleanup(erm._reset_child_proc_shutdown)
        self.addCleanup(erm._terminate_active_child_procs, block_workers=False)
        erm._reset_child_proc_shutdown()

        started = threading.Event()
        killed = threading.Event()
        spawned_cmds = []

        class _FakePopen:

            def __init__(self, cmd, *_a, **_kw):
                spawned_cmds.append(list(cmd))
                self.killed = False

            def poll(self):
                return -9 if self.killed else None

            def communicate(self, timeout=None):
                started.set()
                killed.wait(timeout=3.0)
                return ('', '')

            def kill(self):
                self.killed = True
                killed.set()

            def wait(self, timeout=None):
                return -9

        worker_out = []

        def run_slow():
            worker_out.append(_REAL_RUN_CMD(['fake-adb', 'devices'],
                                            timeout=10))

        with patch.object(erm.subprocess, 'Popen', _FakePopen):
            t = threading.Thread(target=run_slow)
            t.start()
            self.assertTrue(started.wait(timeout=3.0),
                            'worker Popen never entered communicate()')
            with erm._ACTIVE_CHILD_PROCS_LOCK:
                self.assertEqual(len(erm._ACTIVE_CHILD_PROCS), 1)
            erm._terminate_active_child_procs(block_workers=True)
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive(),
                             'worker subprocess was not terminated')
            self.assertTrue(killed.is_set())

            # Subsequent worker run_cmd calls while shut down return immediately without spawning.
            late = []
            t2 = threading.Thread(
                target=lambda: late.append(_REAL_RUN_CMD(['fake-adb'],
                                                         timeout=5)))
            t2.start()
            t2.join(timeout=2.0)
            self.assertEqual(late, [''])
            self.assertEqual(len(spawned_cmds), 1)


if __name__ == '__main__':
    unittest.main()
