# pulse.py
# X attention on held positions. a read is valid for PULSE_VALID_MIN; after that the watcher treats X as unknown.
# a failed or thin read is 'unknown', never 'dead' and never 'steady'. a closed position is never touched.
# cadence: hourly (config PULSE every_min 60). PAID (xAI): refuses without an approved XAI_DAILY_BUDGET_USD.
# OFF until a budget is approved and credits exist; model compatibility awaiting verification.
import time
import settings, ledger, book, jobs
from grok import ask, validate_pulse, BudgetError, ModelOutputError
from prompts import PULSE_PROMPT
from util import dumps, fmt, redact


def run():
    # AWAITING_FUNDING: skip before any paid work. position monitoring and exits run in watchd and never
    # depend on pulse; a missing read just leaves X 'unknown' after PULSE_VALID_MIN.
    jobs.require_funding()
    now = time.time()
    held = book.open_positions()
    if not held:
        raise jobs.Skip("no open positions")
    n = 0
    for p in held:
        state, note, cid, v = "unknown", "", None, None
        try:
            raw, cid = ask("pulse", PULSE_PROMPT, {"symbol": p["symbol"], "mint": p["mint"],
                                                   "held_since": fmt(p["opened_at"]), "x_read_at_entry": p["x_read"]},
                           days_back=1, effort="low")
            v = validate_pulse(raw)
            state, note = v["state"], v["note"]
        except BudgetError as e:
            print(f"pulse stopped: {e}")
            raise jobs.Skip(f"pulse stopped: {e}") from None
        except ModelOutputError as e:
            note = f"invalid model output: {e}"
        except Exception as e:
            note = f"pulse failed: {redact(e)}"
        valid = state != "unknown"
        until = now + settings.get("PULSE_VALID_MIN") * 60 if valid else None
        with ledger.write() as c:
            c.execute("INSERT INTO social_reads(time,job,mint,position_id,grok_call_id,result,valid,"
                      "sample_posts_last_hour,sample_posts_hour_before,evidence,note,valid_until) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (now, "pulse", p["mint"], p["id"], cid, state, int(valid),
                       (v or {}).get("sample_posts_last_hour"), (v or {}).get("sample_posts_hour_before"),
                       dumps((v or {}).get("evidence")), note[:300], until))
            if valid:   # never resurrect a position that closed while Grok was thinking
                c.execute("UPDATE positions SET pulse=?, pulse_at=?, pulse_valid_until=? "
                          "WHERE id=? AND status IN ('open','closing')", (state, now, until, p["id"]))
        print(f"{p['symbol']}: X {state} ({note})")
        n += 1
    return f"{n} positions read"


if __name__ == "__main__":
    a = jobs.cli()
    raise SystemExit(jobs.main("pulse", run, trigger=a.trigger, routine_id=a.routine_id))
