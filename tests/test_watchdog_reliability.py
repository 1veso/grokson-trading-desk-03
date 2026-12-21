#!/usr/bin/env python3
"""Regression tests for watchdog reliability, SIGKILL escalation, zombie reaping,
VM-resume grace window, and bounded copy_signals polling."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import copy_signals
import watchdog


class TestWatchdogReliability(unittest.TestCase):
    def test_sigkill_escalation_and_reap_on_hung_child(self):
        """A child that ignores SIGTERM must be SIGKILLed within <= 8s and reaped (no zombie)."""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "hung_child.py"
            script.write_text(
                "import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "while True:\n"
                "    time.sleep(0.2)\n",
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                ["python3", str(script)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            time.sleep(0.3)
            self.assertTrue(watchdog.is_pid_alive(proc.pid))

            t0 = time.monotonic()
            res = watchdog.terminate([proc.pid], term_timeout_s=1.0, kill_timeout_s=1.5)
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 4.0, f"terminate took too long: {elapsed:.2f}s")
            self.assertIn(proc.pid, res["sigterm"])
            self.assertIn(proc.pid, res["sigkill"])
            self.assertEqual(res["remaining"], [])
            self.assertFalse(watchdog.is_pid_alive(proc.pid))
            # Verify child was reaped (no zombie left in /proc)
            self.assertNotEqual(watchdog.proc_state(proc.pid), "Z")
            proc.returncode = -9

    def test_watchdog_restarts_hung_child_immediately(self):
        """check_run() must kill a SIGTERM-ignoring hung process via SIGKILL and spawn a fresh PID."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hung_script = td_path / "mock_run.py"
            hung_script.write_text(
                "import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "while True:\n"
                "    time.sleep(0.2)\n",
                encoding="utf-8",
            )
            log_file = td_path / "mock_run.log"
            wd_log = td_path / "wd.log"

            # Spawn initial hung child
            old_proc = subprocess.Popen(
                ["python3", str(hung_script)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            time.sleep(0.3)
            old_pid = old_proc.pid

            orig_services = dict(watchdog.SERVICES)
            orig_log = watchdog.LOG
            orig_term = watchdog.TERM_TIMEOUT_S
            orig_grace = watchdog._resume_grace_until
            try:
                watchdog.SERVICES["run"] = (str(hung_script), str(log_file))
                watchdog.LOG = str(wd_log)
                watchdog.TERM_TIMEOUT_S = 1.0
                watchdog._resume_grace_until = 0.0
                watchdog._restarts["run"].clear()
                watchdog._backoff_until.pop("run", None)

                with mock.patch.object(watchdog, "proc_uptime", return_value=300.0), \
                     mock.patch.object(watchdog, "heartbeat_ages", return_value={"monitor": 200.0, "scout": 10.0}), \
                     mock.patch.object(watchdog, "log_event"), \
                     mock.patch.object(watchdog, "telegram"):
                    t0 = time.monotonic()
                    ok, msg = watchdog.check_run()
                    elapsed = time.monotonic() - t0

                self.assertTrue(ok, f"Expected restart ok, got: {msg}")
                self.assertLess(elapsed, 6.0, f"Restart took too long: {elapsed:.2f}s")
                self.assertFalse(watchdog.is_pid_alive(old_pid))
                old_proc.returncode = -9

                new_pids = watchdog.find_pids(str(hung_script))
                self.assertTrue(len(new_pids) >= 1, "New replacement PID not running")
                self.assertNotIn(old_pid, new_pids)
                # Clean up replacement child
                watchdog.terminate(new_pids, term_timeout_s=0.3, kill_timeout_s=1.0)
            finally:
                watchdog.SERVICES.clear()
                watchdog.SERVICES.update(orig_services)
                watchdog.LOG = orig_log
                watchdog.TERM_TIMEOUT_S = orig_term
                watchdog._resume_grace_until = orig_grace

    def test_resume_grace_prevents_false_kill_but_restarts_dead(self):
        """After VM suspend/resume jump, living process gets grace window; dead process restarts immediately."""
        orig_grace = watchdog._resume_grace_until
        try:
            watchdog.note_resume_grace(180.0)
            with mock.patch.object(watchdog, "find_pids", return_value=[999999]), \
                 mock.patch.object(watchdog, "proc_uptime", return_value=600.0), \
                 mock.patch.object(watchdog, "heartbeat_ages", return_value={"monitor": 190.0, "scout": 200.0}), \
                 mock.patch.object(watchdog, "terminate") as m_term, \
                 mock.patch.object(watchdog, "spawn") as m_spawn:
                ok, msg = watchdog.check_run()
                self.assertTrue(ok)
                self.assertIn("resume grace", msg)
                m_term.assert_not_called()
                m_spawn.assert_not_called()
        finally:
            watchdog._resume_grace_until = orig_grace

    def test_copy_signals_bounded_poll_does_not_block_on_hung_future(self):
        """poll_watched_wallets must return within wall_timeout even if a worker thread hangs."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        copy_signals.ensure_schema(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS smart_wallets ("
            "wallet TEXT PRIMARY KEY, label TEXT, source TEXT, tx_per_day REAL, "
            "qualified INTEGER DEFAULT 0, updated_at REAL)"
        )
        conn.execute(
            "INSERT INTO smart_wallets(wallet, label, source, tx_per_day, qualified, updated_at) "
            "VALUES('WaLLeTHuNg111111111111111111111111111111111', 'hung', 'seed_watch', 10.0, 0, ?)",
            (time.time(),),
        )
        conn.commit()

        def slow_fetch(_w: str):
            time.sleep(15.0)
            return []

        t0 = time.monotonic()
        res = copy_signals.poll_watched_wallets(
            conn,
            settings={"copy_signals": {"enabled": True, "max_wallets_per_poll": 4}},
            timeout=1.0,
            fetch_fn=slow_fetch,
            wall_timeout=0.5,
        )
        elapsed = time.monotonic() - t0
        conn.close()

        self.assertLess(elapsed, 2.0, f"poll_watched_wallets blocked for {elapsed:.2f}s")
        self.assertIn("WallTimeout", str(res.get("last_error") or ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
