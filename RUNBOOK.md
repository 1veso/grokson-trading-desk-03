# DEV WATCH runbook (PAPER)

All commands: `cd /workspace/desk` first, `python3` only. PAPER=True. No wallet, key, signing, swap or transfer.

## Processes
- `watchsup.py`: supervisor that runs `watchd.py` and restarts it after any crash (backoff 1,2,4..60 s,
  reset after 5 min healthy). Flock singleton (run/watchsup.lock); log run/watchsup.log; state run/watchsup.json.
  It never starts a second watchd: if watchd exits rc 3 (lock held) it just re-checks every 5 s.
- `watchd.py`: the ONLY continuous watcher (20 s cycles, runs with an empty book too). Flock singleton
  (run/watchd.lock). After a crash it records a `monitoring_gap` warn event with the gap length.
- New entries are blocked (`monitoring_unhealthy:*`) whenever the watchd lock is free, the heartbeat is
  stale, or wallet/market reads are too old.
- `bash start.sh`: start the supervisor (and so watchd) under setsid/nohup.
  `bash stop.sh`: stop the supervisor (it stops watchd cleanly), then any bare watchd.
  `bash status.sh`: rc 0 ok, 1 watchd down, 2 heartbeat stale, 4 watchd ok but supervisor down.
  `bash ensure.sh`: backup (10-min routine): restarts the supervisor if it died, kill -9s a hung watchd.
- Why our own supervisor: the box has no usable restart facility (PID 1 is tini, systemctl has no user
  bus, no cron, no supervisord/runit/s6).
- `watch.py` has no loop; `--once` refuses while watchd runs.

## Routines (server-side, declared in dashboard/schedules.json)
Every routine command passes `--trigger routine --routine-id <id>`; only runs with trigger=routine count as
"observed" in job_runs (manual runs default to `--trigger manual`; legacy rows without a trigger are "origin
unprovable"; the `test` trigger is unused, there is no test-invocation API).
| id | schedule (Europe/Berlin) | command |
|---|---|---|
| dev-watch-watchdog | every 10 min | `cd /workspace/desk && bash ensure.sh --trigger routine --routine-id dev-watch-watchdog` |
| dev-watch-pulse | hourly at :30 | `cd /workspace/desk && python3 pulse.py --trigger routine --routine-id dev-watch-pulse` |
| dev-watch-scan | every 2 h at :00 | `cd /workspace/desk && python3 scan.py --trigger routine --routine-id dev-watch-scan` |
| dev-watch-daily-report | 21:30 daily | `cd /workspace/desk && python3 report.py --trigger routine --routine-id dev-watch-daily-report` |
Scan and pulse fire now but their paid calls are gated (`awaiting_funding`, later `trial_not_active`): they
record a `skipped` job_run and make no xAI request. `bash status.sh` / the dashboard show declared vs observed.

## Gates (run/funding.json, ledger meta)
- paid research: `run/funding.json` AWAITING_FUNDING (fail closed) or FUNDED. `python3 desk.py funding status|hold`.
- new paper entries: need FUNDED AND an active measured trial (`book.entry_gate`: `entries_gated:awaiting_funding`
  / `entries_gated:trial_not_active`, both transient). Exits, ticks and accounting always run.
- dashboard banner `PREPARED — AWAITING XAI` only when every unpaid check passes from recorded evidence
  (watcher rc 0, supervisors up, free sources HEALTHY, approved budget, watchdog + pulse observed as routine runs);
  otherwise `NOT PREPARED — missing: ...`.

## Activation: ONE command, after the owner says xAI credits are ready
`cd /workspace/desk && python3 desk.py activate --credits-ready`
1. PAPER must be True (else exit 9). Trial already active: prints it, no call, exit 0 (idempotent).
2. `--credits-ready` records FUNDED (by owner). Without it and AWAITING: exit 2, nothing called.
   Choice: FUNDED is required (and recorded by this command) so no paid call is ever possible before the owner says so.
3. unpaid checks first (budget in config.py, free sources HEALTHY, watcher rc 0, routines declared and observed):
   any NO -> exit 3, no paid call (gate stays FUNDED; FUNDED without a trial spends nothing by itself).
4. one bounded `grok.verify` (no tools, no retry, no model switch); reused if one succeeded since FUNDED. Fail -> exit 4.
5. one genuine scan (X search), research-only (no entry), cost printed from grok_calls; zero leads is fine;
   reused if one succeeded since FUNDED. Fail -> exit 5.
6. measured 7-day trial started once (`trial_activate`, all checks); refused -> exit 6. Then autonomous PAPER entries.
On any failure nothing is rolled back or deleted; fix the printed blocker and re-run the same command.
Paid steps that remain: exactly the verify + one scan inside this command, then the scheduled scan/pulse spend.
(`desk.py trial-activate` still exists and is what step 6 calls; `trial-start` is retired.)

## xAI
Model `config.MODEL`; last result HTTP 403 (no credits) 2026-11-02 19:58 CET. Budget: approved
`XAI_DAILY_BUDGET_USD` in config.py. Each call holds a per-job reserve before it is sent; the real cost replaces
the reserve; unknown cost stays at the reserve; max 3 in flight; no call if spent + reserved + next > cap.
`python3 desk.py budget` shows it. Never swap the model or raise limits silently. Existing reservations and
unresolved charges are left as they are.

## Free sources
- `python3 probe_free.py [LABEL...]`: bounded probe (USDC, BONK, JUP + up to 3 new Dexscreener Solana profiles),
  1.5 s between requests, stops on 429, no xAI, no entry. Results: proposals/free_probe.txt.
- provider health (srchealth, scope provider) is separate from token coverage (scope token): a token the
  provider refuses (e.g. rugcheck 400 "unable to generate report", body kept redacted) rejects that candidate
  only; a required provider that is DOWN blocks entries (`source_down`) and suspends paid scans (`scan_suspended`).

## Startup, dependencies, downtime
- code `/workspace/desk`, `/usr/bin/python3` 3.13.5. Stdlib except ONE third-party package: `requests` 2.34.2
  (+ urllib3 2.8.0, certifi, idna, charset-normalizer) pip-installed in `/usr/local/lib/python3.13/dist-packages`
  (not a Debian package). It is on the same persistent box disk as /workspace, so it survives turns and box
  wakes; a box reset/re-image would remove it: `pip install requests` (box reference: "a tool that went missing
  just needs reinstalling").
- state is the ledger (desk.db, WAL) + run/*.json; nothing is held only in memory. stop flags are respected:
  `stop.sh` / `dashboard/stop.sh` write a stop marker and `ensure.sh` does not restart an intentionally stopped part.
- after downtime: watchd records a `monitoring_gap` event (and the gap on each open position), entries stay
  blocked until wallet/market reads are fresh again, exits use a quote fetched after resume at the observed
  price, and no fill is ever back-dated or invented for the gap (tests T22, test_watchd_records_gap_after_crash).

## Hosting limitations (unattended operation)
- Only the server-side watchdog routine can restart processes after the box restarts or wakes; the box has no
  init/cron/systemd of its own. That is declared, not guaranteed.
- Box sleep: `/home/box/reference` mentions locks "left over from a wake", so the box can sleep; whether processes
  keep running or a routine wakes it is NOT documented: unknown.
- Routine inactivity pausing and usage/plan limits stopping routines: NOT documented in /home/box/reference: unknown.
- So no recovery-time guarantee (no "within 10 minutes" claim). The dashboard lists these as platform limitations.
- Smallest change for stronger unattended operation (not done): a small always-on VPS with
  `python3 + requests`, copy /workspace/desk, two systemd units (`watchsup` and the dashboard server, `Restart=always`,
  bound to 127.0.0.1) and systemd timers replacing the 4 routines with the same commands and
  `--trigger routine --routine-id ...`. No code change required beyond paths.

## Manual
- check a CA: `python3 enter.py <mint>` (SKIPs at the Grok stage while no budget)
- live-mode fills (not used in PAPER): `python3 book.py fill <request_id> <qty> <price> --ref <tx>`
- tests: `python3 -m unittest discover -s tests -v` (temp DBs and temp run dirs only)

## Scan rule in code (pending approval) and spend analysis
- The article's scanner rule (>=3 distinct accounts posted the mint, >=2 older than 6 months) is checked in code by
  `grok.scan_rule` once `proposals/scan_rule_additions.diff` is applied to config.py. Until then it is OFF (prompt only).
  Unknown account age never counts as aged. Rejected leads are logged in social_reads.note and printed by scan.py.
- Spend: see proposals/budget_analysis.md. The $30/day cap is an admission cap, not a hard maximum; the hard ceiling
  is the xAI prepaid balance (invoiced limit $0, auto top-up off).
