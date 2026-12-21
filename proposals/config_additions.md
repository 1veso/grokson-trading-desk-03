# Pending config.py additions (awaiting approval; config.py NOT edited)

Apply after approval:  `cd /workspace/desk && patch -p1 < proposals/config_additions.diff`
The diff is append-only: every existing config.py line (PAPER=True, MODEL, all ENTRY/WATCH/PULSE/EXIT
thresholds) is untouched. All values except the two marked PROPOSED equal what the code already uses
as built-in defaults (settings.py), so approving them changes no behaviour, it only makes them visible
and owned in config.py. Verified: the suite passes (52/52) on a patched copy.

## Per setting
| setting | value | why |
|---|---|---|
| DB_PATH | desk.db | SQLite ledger (WAL); CSV/JSON are exports of it |
| RUN_DIR | run | pid, lock, heartbeat, logs, trial.json, routines.json |
| WATCH_EVERY_SEC | 20 | article's watcher cadence |
| RPC_COMMITMENT | confirmed | read-only RPC reads at confirmed commitment |
| HTTP_CONNECT_TIMEOUT_SEC / RPC / DEXSCREENER / RUGCHECK / QUOTE / XAI _TIMEOUT_SEC | 5 / 8 / 8 / 20 / 8 / 120 | bounded network waits so a slow source can't stall a cycle |
| SOURCE_DEADLINE_SEC | 15 | hard cap for the wallet / market tasks inside one 20s cycle |
| HEARTBEAT_STALE_SEC | 90 | after this the heartbeat is stale: status rc 2, entries block, ensure.sh kills/restarts |
| RPC_HEALTH_MAX_AGE_SEC | 120 | entries need a wallet read at least this recent |
| MARKET_HEALTH_MAX_AGE_SEC | 180 | entries need a market read this recent while holding |
| PRICE_STALE_SEC | 60 | older prices are shown stale and never drive exit rules |
| MAX_SLOT_SKEW | 150 | ~60s; reads further apart are not combined as one snapshot |
| POOL_MISSING_CONFIRM_TICKS | 2 | pinned pool must be missing 2 ticks running before it counts as a signal |
| MAX_OWNER_REFRESH_PER_CYCLE | 20 | bounds getTokenAccountsByOwner calls per cycle (public RPC limits) |
| GAP_ALERT_SEC | 60 | observation gaps longer than this are counted in coverage |
| MIN_COHORT_OWNERS | 10 | holder-exit rule needs a 10-owner non-pool cohort, else it is INACTIVE |
| QUOTE_URL | Jupiter lite quote GET | read-only paper pricing; no swap/sign endpoint exists in the code |
| QUOTE_SLIPPAGE_BPS | 300 | sent with the quote request only |
| PAPER_DELAY_HAIRCUT_BPS | 100 | adverse move during execution delay, applied once to paper fills |
| PAPER_NETWORK_FEE_USD | 0.01 | modelled fee per paper swap |
| QUOTE_MAX_AGE_SEC | 10 | a quote older than this at commit is discarded |
| POST_EXIT_OBS_MIN / _WINDOW_MIN | 60 / 15 | post-exit price observed between +60 and +75 min, else "missing" |
| **XAI_DAILY_BUDGET_USD** | **30.0 (PROPOSED; today None)** | hard cap per Europe/Berlin day; see below |
| **XAI_CALL_RESERVE_USD** | **scan 0.50, entry 0.40, pulse 0.25, verify 0.01 (PROPOSED; defaults 0.40/0.40/0.20/0.01)** | amount held per call before it is sent, ~1.5x the estimate |
| XAI_UNKNOWN_COST_RESERVE_USD | 0.50 | legacy rows that pre-date reserve recording are counted at this |
| XAI_MAX_IN_FLIGHT | 3 | max concurrent xAI calls; bounds the overshoot |
| ENTRY_MIN_EVIDENCE_POSTS / _DISTINCT_AUTHORS | 2 / 2 | model "buy" needs 2 cited posts from 2 authors, else SKIP |
| PULSE_MIN_EVIDENCE_POSTS | 1 | a pulse read needs one cited post |
| PULSE_VALID_MIN | 120 | a pulse older than this is "unknown", never acted on |
| RETRY_TRANSIENT_MIN / TOO_FRESH_MIN / CAPACITY_MIN / THRESHOLD_HOURS / TERMINAL_HOURS | 15 / 15 / 30 / 6 / 48 | when a skipped lead may be re-checked, by reason class |
| SCAN_MAX_LEADS | 8 | article: leads[:8] |
| RISK_DAY_TZ / REPORT_TZ | Europe/Berlin | daily loss/entry/budget reset and the 21:30 report |
| TOKEN2022_ALLOWED_EXTENSIONS | metadataPointer, tokenMetadata | any other Token-2022 extension is rejected |
| ALLOWED_QUOTE_TOKENS | WSOL, USDC, USDT | only pools quoted in these are used |

## Budget proposal (target mode: scan every 2h, hourly pulse per held position, max 4 open)
ESTIMATES from the article's prices ($5 per 1k posts fetched = $0.005/post; $2/M input, $6/M output tokens).
They stay estimates until real cost ticks are recorded (`python3 desk.py budget`). Assumed volumes:

| call | posts | in tok | out tok | estimate | reserve |
|---|---|---|---|---|---|
| scan | 50 | 25k | 4k | $0.25 + $0.05 + $0.024 = ~$0.32 | $0.50 |
| entry check | 40 | 20k | 3k | $0.20 + $0.04 + $0.018 = ~$0.26 | $0.40 |
| pulse | 25 | 12k | 2k | $0.125 + $0.024 + $0.012 = ~$0.16 | $0.25 |
| verify | 0 | <1k | <100 | < $0.001 | $0.01 |

Daily, worst case (4 held all day, 3 entry checks per scan): 12 scans $3.84 + 36 entry checks $9.36 +
96 pulses $15.36 = ~$28.56. Typical (1 held, 1 entry check per scan): ~$10.80.
**Proposed cap: $30/day.** When it binds, later calls that day are refused (logged), never forced.

### In-flight handling (implemented in grok.py, tested in tests/test_activation.py T19)
1. Before a call: inside one SQLite write transaction it computes committed = actual cost of finished
   calls + the stored reserve of every call without a final cost (in flight, failed, or no cost returned).
   If in_flight >= 3, or committed + this call's reserve > cap, the call is refused and never sent.
   Otherwise the 'started' row is inserted with its reserve in the same transaction, so concurrent
   callers can't over-commit (test: 5 concurrent pulses with room for 2 -> exactly 2 sent).
2. On response with cost ticks: the actual cost replaces the reserve.
3. Unknown cost (HTTP error, timeout, no ticks returned): stays counted at the full reserve.

### 7-day maximum exposure
Overshoot only comes from calls already admitted when spend crosses the cap: at most
3 in flight x (actual - reserve). If actual is up to 3x the estimate, the biggest overrun is a scan,
$0.96 - $0.50 = $0.46, so the worst case is 3 x $0.46 = ~$1.38/day.
**7-day maximum = 7 x $30 + 7 x $1.38 = $219.66** (planning figure, ~$76 at the typical rate).
Caveats: if xAI returns no cost ticks, spend is only estimated at the reserve and the real figure could
differ. A call costing more than 3x the estimate would raise the overshoot. Recommend also setting an
xAI console spending limit (e.g. $220) as an outside hard backstop.
