"""Clock-jump regressions. No network, live signals, config edits or desk writes."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import ensure
import watchd
import watchsup


class RuntimeClock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hb = os.path.join(self.tmp.name, "heartbeat.json")
        for name, value in (("HB", self.hb), ("RUN", self.tmp.name)):
            p = mock.patch.object(watchsup, name, value)
            p.start(); self.addCleanup(p.stop)

    def heartbeat(self, **kw):
        with open(self.hb, "w") as f:
            json.dump({"pid": 42, "alive_at": 1000, "alive_mono": 100, **kw}, f)

    def test_resume_wall_jump_does_not_kill_sleeping_watcher(self):
        self.heartbeat()
        # Before fix: 3 days wall time => SIGKILL despite only 1s runtime.
        self.assertEqual(watchsup.hb_age(42, 990, 1000+3*86400,
                         began_mono=90, now_mono=101), 1)

    def test_real_runtime_stall_still_exceeds_unchanged_threshold(self):
        self.heartbeat()
        age = watchsup.hb_age(42, 990, 1100, began_mono=90, now_mono=200)
        self.assertEqual(age, 100)
        self.assertGreater(age, watchsup.HUNG_SEC)

    def test_backward_wall_jump_does_not_mask_stall(self):
        self.heartbeat()
        self.assertEqual(watchsup.hb_age(42, 990, 0,
                         began_mono=90, now_mono=200), 100)

    def test_new_child_gets_runtime_start_not_previous_heartbeat(self):
        self.heartbeat(pid=41)
        self.assertEqual(watchsup.hb_age(42, 1000, 99999,
                         began_mono=100, now_mono=110), 10)

    def test_legacy_and_corrupt_heartbeat_fail_closed(self):
        with open(self.hb, "w") as f:
            json.dump({"pid": 42, "alive_at": 1000}, f)
        self.assertEqual(watchsup.hb_age(42, 990, 1100, began_mono=90, now_mono=101), 100)
        with open(self.hb, "w") as f:
            f.write("{")
        self.assertEqual(watchsup.hb_age(42, 990, 1100, began_mono=90, now_mono=200), 110)

    def test_cadence_never_reads_wall_time(self):
        with mock.patch.object(watchd, "stop", False), \
             mock.patch.object(watchd.time, "time", side_effect=AssertionError("wall clock used")), \
             mock.patch.object(watchd.time, "monotonic", side_effect=[10, 10.5, 11]), \
             mock.patch.object(watchd.time, "sleep") as sleep:
            watchd.wait_for_next_cycle(10, 1)
        self.assertEqual(sleep.call_count, 2)

    def test_clock_gap_remains_a_reported_monitoring_gap(self):
        with mock.patch.object(watchd, "log") as log, \
             mock.patch("ledger.write") as write, mock.patch("ledger.event") as event:
            watchd.record_clock_gap((1000, 100), 2000, 101)
            self.assertIn("Not proof of a watcher deadlock", log.call_args.args[0])
            self.assertEqual(event.call_args.args[1], "monitoring_clock_gap")
            event.reset_mock()
            watchd.record_clock_gap((1000, 100), 1020, 120)
            event.assert_not_called()

    def test_blocked_main_dumps_stack_without_forging_heartbeat(self):
        script = r"""
import sys, types, time, os
import config
config.RUN_DIR = sys.argv[1]
config.HEARTBEAT_STALE_SEC = 2
import watchd
class Watcher:
    pool = types.SimpleNamespace(shutdown=lambda **kw: None)
    def cycle(self):
        time.sleep(1.3)
        assert not os.path.exists(watchd.HB), 'blocked cycle fabricated a heartbeat'
        watchd.stop = True
        return []
sys.modules['watch'] = types.SimpleNamespace(Watcher=Watcher)
sys.modules['book'] = types.SimpleNamespace(open_positions=lambda: [])
raise SystemExit(watchd.main())
"""
        result = subprocess.run([sys.executable, "-c", script, self.tmp.name],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(self.tmp.name, "watchd.stacks.log")) as f:
            stack = f.read()
        self.assertIn("Timeout", stack)
        self.assertIn("in cycle", stack)
        with open(self.hb) as f:
            self.assertEqual(json.load(f)["cycle"], 1)

    def test_stack_signal_only_when_handler_advertised(self):
        for advertised in (False, True):
            self.heartbeat(stack_signal=advertised)
            with mock.patch.object(watchsup.os, "kill") as kill, \
                 mock.patch.object(watchsup, "event"), mock.patch.object(watchsup, "log"), \
                 mock.patch.object(watchsup.time, "sleep"):
                watchsup.kill_hung(42, 100, 0)
            expected = [mock.call(42, signal.SIGUSR1)] if advertised else []
            self.assertEqual(kill.call_args_list, expected + [mock.call(42, signal.SIGKILL)])

    def test_backup_watchdog_also_avoids_false_wall_clock_kill(self):
        self.heartbeat()
        with mock.patch.object(ensure, "RUN", self.tmp.name), \
             mock.patch.object(ensure.desk, "_health_rc", return_value=2), \
             mock.patch.object(ensure.desk, "_read_json", return_value={"alive_at": 1000}), \
             mock.patch.object(ensure.desk, "_alive", return_value=42), \
             mock.patch.object(ensure.desk, "supervisor", return_value={"alive": True}), \
             mock.patch.object(watchsup, "hb_age", return_value=1), \
             mock.patch.object(watchsup, "kill_hung") as kill, \
             mock.patch.object(ensure, "_sh") as start:
            self.assertIn("entries blocked", ensure.watcher())
            kill.assert_not_called(); start.assert_not_called()


class ResumeContinuity(unittest.TestCase):
    @staticmethod
    def clock(wall, mono, boot=None):
        return {"wall": wall, "mono": mono, "boot": mono if boot is None else boot}

    def test_pause_with_all_clocks_advancing_is_not_child_hang(self):
        g = watchsup.ObservationGuard(self.clock(1000, 100))
        g.observe(self.clock(1001, 101))
        resumed = g.observe(self.clock(1102, 202))
        self.assertTrue(resumed["scheduling_gap"])
        self.assertFalse(g.hung(102, resumed))
        # Main remains stuck: only an uninterrupted HUNG_SEC runtime can convict.
        for tick in range(203, 293):
            observed = g.observe(self.clock(900 + tick, tick))
            self.assertFalse(g.hung(1000, observed))
        observed = g.observe(self.clock(1193, 293))
        self.assertTrue(g.hung(1000, observed))

    def test_linux_suspend_boot_advances_monotonic_does_not(self):
        g = watchsup.ObservationGuard(self.clock(1000, 100, 100))
        resumed = g.observe(self.clock(1201, 101, 301))
        self.assertTrue(resumed["scheduling_gap"])
        self.assertEqual(resumed["poll_elapsed_sec"], {"wall": 201, "mono": 1, "boot": 201})
        self.assertFalse(g.hung(102, resumed))

    def test_wall_clock_only_jump_is_recorded_not_called_deadlock(self):
        g = watchsup.ObservationGuard(self.clock(1000, 100))
        resumed = g.observe(self.clock(1201, 101))
        self.assertTrue(resumed["scheduling_gap"])
        self.assertFalse(g.hung(102, resumed))

    def test_real_stall_detected_at_existing_90_second_limit(self):
        g = watchsup.ObservationGuard(self.clock(1000, 100))
        for elapsed in range(1, 91):
            observation = g.observe(self.clock(1000 + elapsed, 100 + elapsed))
            self.assertFalse(g.hung(elapsed, observation))
        observation = g.observe(self.clock(1091, 191))
        self.assertTrue(g.hung(91, observation))

    def test_repeated_supervisor_starvation_does_not_invent_child_deadlock(self):
        g = watchsup.ObservationGuard(self.clock(1000, 100))
        for elapsed in range(10, 1000, 10):
            observation = g.observe(self.clock(1000 + elapsed, 100 + elapsed))
            self.assertFalse(g.hung(1000, observation))

    def test_source_future_timeout_uses_monotonic_deadline(self):
        import watch
        w = watch.Watcher()
        try:
            future = mock.Mock()
            future.result.return_value = {"ok": True}
            with mock.patch.object(watch.time, "time", side_effect=AssertionError("wall used")), \
                 mock.patch.object(watch.time, "monotonic", return_value=100):
                self.assertEqual(w._result(future, 115), ({"ok": True}, None))
            future.result.assert_called_once_with(timeout=15)
        finally:
            w.pool.shutdown(wait=False, cancel_futures=True)

    def test_heartbeat_recovered_during_capture_cancels_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            hb = os.path.join(tmp, "heartbeat.json")
            with open(hb, "w") as f:
                json.dump({"pid": 42, "stack_signal": True}, f)
            with mock.patch.object(watchsup, "RUN", tmp), mock.patch.object(watchsup, "HB", hb), \
                 mock.patch.object(watchsup.os, "kill") as kill, \
                 mock.patch.object(watchsup, "hb_age", return_value=0), \
                 mock.patch.object(watchsup, "event") as event, mock.patch.object(watchsup, "log"), \
                 mock.patch.object(watchsup.time, "sleep"):
                self.assertFalse(watchsup.kill_hung(42, 102, 0))
            self.assertEqual(kill.call_args_list, [mock.call(42, signal.SIGUSR1)])
            event.assert_not_called()
            with open(os.path.join(tmp, "watchd.stacks.log")) as f:
                self.assertIn('"pid": 42', f.read())

    def test_pause_during_stack_capture_also_cancels_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            hb = os.path.join(tmp, "heartbeat.json")
            with open(hb, "w") as f:
                json.dump({"pid": 42, "stack_signal": True}, f)
            guard = mock.Mock()
            guard.observe.return_value = {"scheduling_gap": True, "continuous_sec": 0}
            guard.hung.return_value = False
            with mock.patch.object(watchsup, "RUN", tmp), mock.patch.object(watchsup, "HB", hb), \
                 mock.patch.object(watchsup.os, "kill") as kill, \
                 mock.patch.object(watchsup, "hb_age", return_value=102), \
                 mock.patch.object(watchsup, "event") as event, mock.patch.object(watchsup, "log"), \
                 mock.patch.object(watchsup.time, "sleep"):
                self.assertFalse(watchsup.kill_hung(42, 102, 0, guard=guard))
            self.assertEqual(kill.call_args_list, [mock.call(42, signal.SIGUSR1)])
            event.assert_not_called()

    def test_real_sigstop_resume_pair_does_not_false_kill(self):
        # Only two synthetic subprocesses are paused, never the real desk/box.
        writer = r"""
import json,os,sys,time
path=sys.argv[1]
while True:
    with open(path+'.tmp','w') as f: json.dump({'mono':time.monotonic()},f)
    os.replace(path+'.tmp',path)
    time.sleep(.02)
"""
        observer = r"""
import json,sys,time
import watchsup
watchsup.HUNG_SEC=.3
watchsup.POLL_SEC=.02
path,ready=sys.argv[1:]
g=watchsup.ObservationGuard()
end=time.monotonic()+1.5
open(ready,'w').close()
result={'gaps':0,'kill_decisions':0,'age_at_gap':0}
while time.monotonic()<end:
    age=time.monotonic()-json.load(open(path))['mono']
    obs=g.observe()
    if obs['scheduling_gap']:
        result['gaps']+=1
        result['age_at_gap']=max(result['age_at_gap'],age)
    if g.hung(age,obs): result['kill_decisions']+=1
    time.sleep(.02)
print(json.dumps(result),flush=True)
"""
        with tempfile.TemporaryDirectory() as tmp:
            path, ready = os.path.join(tmp, "hb"), os.path.join(tmp, "ready")
            children = []
            try:
                w = subprocess.Popen([sys.executable, "-c", writer, path],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                children.append(w)
                until = time.monotonic() + 3
                while not os.path.exists(path) and time.monotonic() < until:
                    time.sleep(.01)
                self.assertTrue(os.path.exists(path))
                s = subprocess.Popen([sys.executable, "-c", observer, path, ready],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                children.append(s)
                until = time.monotonic() + 3
                while not os.path.exists(ready) and time.monotonic() < until:
                    time.sleep(.01)
                self.assertTrue(os.path.exists(ready))
                time.sleep(.15)
                os.kill(w.pid, signal.SIGSTOP); os.kill(s.pid, signal.SIGSTOP)
                time.sleep(.5)
                os.kill(s.pid, signal.SIGCONT)  # supervisor resumes FIRST: original race
                time.sleep(.06)
                os.kill(w.pid, signal.SIGCONT)
                out, err = s.communicate(timeout=5)
                self.assertEqual(s.returncode, 0, err)
                result = json.loads(out)
                self.assertGreaterEqual(result["gaps"], 1)
                self.assertGreater(result["age_at_gap"], .3)
                self.assertEqual(result["kill_decisions"], 0)
            finally:
                for child in children:
                    if child.poll() is None:
                        os.kill(child.pid, signal.SIGCONT)
                        child.terminate()
                    child.wait(timeout=5)

    def test_backup_restores_observer_instead_of_blind_kill(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(ensure, "RUN", tmp), \
             mock.patch.object(ensure.desk, "_health_rc", side_effect=[2, 2, 0]), \
             mock.patch.object(ensure.desk, "_read_json", return_value={"alive_at": 1}), \
             mock.patch.object(ensure.desk, "_alive", return_value=42), \
             mock.patch.object(ensure.desk, "supervisor", return_value={"alive": False}), \
             mock.patch.object(ensure, "_sh", return_value=(0, "started")) as start, \
             mock.patch.object(ensure, "_event"), mock.patch.object(watchsup, "kill_hung") as kill:
            self.assertIn("recovered", ensure.watcher())
            start.assert_called_once_with("start.sh")
            kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
