# tests run with the paid-research gate OPEN in a temp file, so budget/e2e tests keep exercising admission.
# the real run/funding.json is never read or written by tests. test_funding.py covers the closed gate.
import json, os


def funded(tmp, state="FUNDED"):
    p = os.path.join(tmp, "funding.json")
    with open(p, "w") as f:
        json.dump({"state": state, "set_at": 0, "set_by": "test fixture"}, f)
    return p


def trial_on(now=None):
    """the measured trial is active in the temp DB, so book.entry_gate lets entry-path tests reach the door.
    tests of the gate itself (test_activate.py) start without this."""
    import time, ledger
    now = now or time.time()
    with ledger.write() as c:
        ledger.set_meta(c, "trial_start", now - 3600)
        ledger.set_meta(c, "trial_end", now - 3600 + 7 * 86400)
