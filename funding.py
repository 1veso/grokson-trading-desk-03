# funding.py
# the paid-research gate. run/funding.json (outside config.py) says whether xAI credits are ready.
#   AWAITING_FUNDING : zero xAI requests. grok.ask refuses BEFORE reading the key, before any cost
#                      reservation and before any grok_calls row; scan/pulse/enter/verify record a
#                      'skipped' job_run with reason 'awaiting_funding' and exit 0.
#   FUNDED           : the normal budget admission (grok._budget_ok) decides as before.
# a missing, unreadable or unknown file is AWAITING_FUNDING (fail closed).
# change it only with:  python3 desk.py funding status | hold | ready   ('ready' only when the owner says
# credits are ready). nothing here touches existing reservations or unresolved charges.
import json, os, socket, time
import settings

HERE = os.path.dirname(os.path.abspath(__file__))
AWAITING, FUNDED = "AWAITING_FUNDING", "FUNDED"
REASON = "awaiting_funding"


def path():
    p = settings.get("FUNDING_FILE")
    return p if os.path.isabs(p) else os.path.join(HERE, p)


def read() -> dict:
    """always returns a dict with 'state'. anything but a well-formed FUNDED record is AWAITING_FUNDING."""
    p = path()
    try:
        with open(p) as f:
            d = json.load(f)
        if not isinstance(d, dict) or d.get("state") not in (AWAITING, FUNDED):
            return {"state": AWAITING, "fail_closed": f"unrecognised content in {os.path.basename(p)}"}
        return d
    except FileNotFoundError:
        return {"state": AWAITING, "fail_closed": f"{os.path.basename(p)} missing"}
    except Exception as e:
        return {"state": AWAITING, "fail_closed": f"{os.path.basename(p)} unreadable: {type(e).__name__}"}


def funded() -> bool:
    return read().get("state") == FUNDED


def blocker() -> str | None:
    """None when paid research may proceed to budget admission, else the reason string."""
    d = read()
    if d.get("state") == FUNDED:
        return None
    why = d.get("fail_closed") or f"state {AWAITING} set {d.get('set_at_local', '?')} by {d.get('set_by', '?')}"
    return f"{REASON}: paid xAI research disabled ({why}); no request sent, nothing reserved"


def set_state(state: str, by: str, note: str = "") -> dict:
    assert state in (AWAITING, FUNDED)
    prev = read()
    now = time.time()
    d = {"state": state, "set_at": now,
         "set_at_local": time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now)),
         "set_by": by, "note": note, "host": socket.gethostname(),
         "previous": {k: prev.get(k) for k in ("state", "set_at_local", "set_by", "fail_closed") if prev.get(k)}}
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, p)
    try:
        fd = os.open(os.path.dirname(p), os.O_RDONLY); os.fsync(fd); os.close(fd)
    except OSError:
        pass
    try:
        import ledger
        with ledger.write() as c:
            ledger.event(c, "funding", f"paid research gate -> {state} (by {by}){': ' + note if note else ''}"[:300],
                         "warn" if state == FUNDED else "info")
    except Exception:
        pass
    return d
