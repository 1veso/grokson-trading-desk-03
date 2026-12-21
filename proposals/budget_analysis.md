# xAI spend: what is enforced vs. what is projected (corrected 2026-11-02)

**Correction.** Earlier I wrote "worst-case overshoot ~$1.38/day" and "7-day maximum ~$219.66". Those numbers
are WITHDRAWN. They assumed each call costs at most 3x its estimate. Nothing in the code or in xAI's API
enforces that. **No code-level hard maximum on xAI spend exists**. The only hard ceiling is on xAI's side:
the prepaid credit balance, plus any invoiced limit or auto top-up (section 4).

## 1. What the code enforces (grok.py `_budget_ok`, `spent_today`, `ask`)
| control | exact behaviour |
|---|---|
| daily admission cap | A call is sent only if `known + reserved + this_reserve <= XAI_DAILY_BUDGET_USD` ($30.00). The check runs inside the same SQLite write transaction that inserts the `started` row, so concurrent callers can't both pass on the same headroom. |
| "day" | Europe/Berlin calendar day (`risk_day`/`day_bounds`). A row belongs to the day of its **admission time** (`grok_calls.time`). |
| known | sum of `cost_in_usd_ticks / 1e10` of calls where xAI returned the cost |
| reserved | every row of the day with no cost and status != refused (in flight, HTTP error, timeout, parse error before usage, crash) counts at its stored reserve: scan $0.50, entry $0.40, pulse $0.25, verify $0.01. Rows with no stored reserve count at XAI_UNKNOWN_COST_RESERVE_USD $0.50. |
| in flight | refuse if >= 3 rows of **today** are `started` |
| unknown cost | never counted as $0: it stays at the reserve until a cost arrives. It is **never** reconciled later with xAI's real bill. |
| per-call limits sent to xAI | `max_turns` = 2 for scan/entry/pulse, 1 for verify. x_search `from_date` = 1 day back for scan/pulse and 2 days back for entry. **No `max_output_tokens`** is sent, so xAI's default applies: 128,000 tokens including reasoning. **No limit on posts or profiles fetched.** |
| exemption | `desk.py verify` (no tools, max_turns 1) skips the cap and in-flight checks, but its reserve is still recorded and counted |

## 2. Why actual spend can exceed $30 on a Berlin day (no bound in our code)
Let k be the last call admitted on a given day. At admission, `known + Σ reserve(open rows) + r_k <= 30`.
The real total for that day is

`total = 30 - headroom + Σ_{calls open when k was admitted, incl. k} (actual_i - reserve_i) + Σ_{unknown-cost rows} (billed_i - reserve_i)`

- **A call's actual cost exceeds its reserve.** The cost is set by xAI after the fact (tokens + $5/1k posts
  fetched + $10/1k profiles fetched). At most 3 calls can be open, so at most 3 calls overshoot "together".
  But each call's overshoot is unbounded by our code. For example, one call fetching 1,000 posts costs $5
  in fetches alone. 128k output/reasoning tokens add more, at a grok-4.7 price I have not verified.
  The admission check only stops the *next* call.
- **Sequential calls can each overshoot.** Overshoot is not limited to the in-flight set. With $1 of
  headroom left, a $0.50-reserve scan is admitted. If it bills $4, the day ends at $33+. Every earlier call
  of the day could also have exceeded its reserve, but those overages were already counted in `known`
  before the next admission. So only the calls still open at the last admission push the total past the cap.
- **Unknown or missing `cost_in_usd_ticks`.** HTTP errors, timeouts and crashes count at the reserve. If xAI
  did bill them (for example, a client timeout after the server finished: undocumented, unknown), the real
  cost is never learned. The ledger can then **under-state** the bill permanently. If a response is 200
  but carries no ticks, the same applies.
- **Midnight.** A call admitted at 23:59 is charged to the admitting day, even if xAI bills it after
  midnight. The in-flight count also resets at midnight, so for up to one request timeout up to 6 calls can
  be open (3 from yesterday + 3 today). Today's cap does not see yesterday's still-open calls.
- **Outside the ledger.** Any other use of the same xAI team (other keys, apps or people) is invisible to
  this cap. The xAI console counts team-wide and by month, not by Berlin day.

## 3. The 7-day trial: enforced ceiling vs. projection
- **Enforced (admission only):** $30 per Berlin calendar day. A 168-hour trial that starts mid-day touches
  **8** Berlin calendar days, and each one gets a fresh $30. So admissions inside the trial window can total
  up to **8 x $30 = $240**, plus unbounded overshoot (section 2). "7 x $30 = $210" is not a code guarantee.
- **The routines do not stop at trial end.** Scan and pulse keep running until you disable them, so spend
  continues at up to $30/day per day after the trial.
- **Recorded actuals: none.** `grok_calls` holds 2 rows, both `verify`, both HTTP 403 ("used all available
  credits or reached its monthly spending limit"), with cost_ticks NULL. The ledger currently counts
  $0.51 of reserve for them today; xAI very likely did not bill them, but that is unknown. **There is no
  measured per-call cost to project from.**
- **Projection (estimate, not a limit):** I used the article's prices and assumed fetch volumes
  (scan ~$0.32, entry ~$0.26, pulse ~$0.16):
  - typical ~$10.80/day, ~$76 over 7 days
  - heavy ~$28.56/day (4 held all day, 3 entry checks per scan)
  - The first real scan's `cost_ticks` will replace the estimate. Re-project with `python3 desk.py budget`
    and `costs.csv` after the first day.

## 4. Where a true hard ceiling comes from (xAI console, see section 6 for quotes)
- **Prepaid credits are the only hard stop on prepaid usage.** With the invoiced limit at $0 (the default),
  requests are rejected once credits run out.
- **The invoiced (postpaid) spending limit does NOT cap prepaid usage.** It only caps usage billed after the
  credits are gone.
- **Auto top-up refills the balance.** It purchases credits when the balance drops below a threshold. Its
  "maximum total value of top-ups per month" becomes the effective monthly ceiling on top of the balance.
- The docs describe no daily or per-key spending limit. If one exists, I could not find it in the docs.

**Recommended controls (no increase of the approved $30/day authority):**
1. Leave invoiced billing off, with the invoiced limit at $0. Check this in the console under Billing.
2. Keep auto top-up **OFF**. If you enable it, set the monthly top-up maximum to a figure you choose.
3. Load prepaid credits of an amount you choose. That balance is the real hard cap, because xAI rejects
   calls when it is spent. A balance of $30 x N days matches the approved authority for N days.
   A smaller balance just stops research earlier. The desk then refuses or logs calls and never forces a
   trade.
4. Watch `python3 desk.py budget` and the xAI Usage explorer, and compare the two after day 1.

## 5. Possible tightenings (PROPOSALS, not implemented, need your OK; none raises a limit)
| # | change | effect | needs config.py? |
|---|---|---|---|
| P1 | send `max_output_tokens` per job | bounds token cost per call. Too low a value truncates the JSON, which turns into SKIP/unknown. | yes, new per-job number |
| P2 | count `started` rows from the previous Berlin day in the in-flight limit | removes the 6-at-midnight window | no number. Code + test, but a crashed `started` row would then block across midnight, so a staleness window is needed (a number) |
| P3 | treat any day whose recorded actual already exceeds the cap as closed for the following day too / pause on overshoot > X | limits repeat overshoot | yes |
| P4 | auto-disable scan/pulse at trial end or at a cumulative total | caps trial spend in code | yes |
| P5 | reconcile with xAI's usage/billing API | catches billed-but-unrecorded calls | needs a management key (not authorized) |

Done now (reporting only, no spending effect): the `x_posts` column used to fall back to the
`x_search_calls` count when `x_posts_fetched` was missing, which mislabelled calls as posts. It now
records only `x_posts_fetched`, or NULL.

## 6. Sources (fetched 2026-11-02)
- https://docs.x.ai/docs/key-information/billing (same text at https://docs.x.ai/console/billing):
  - "When you have set a $0 invoiced billing limit (default), SpaceXSI will only use your available prepaid
    credits. Your API requests will be automatically rejected once your prepaid credits are depleted."
  - "SpaceXSI will attempt to use your prepaid credits first, and the remaining amount will be charged to
    your default payment method at the end of the month."
  - "Auto top-ups automatically purchase more API credits when your balance drops below a set threshold."
    Configurable: "The top-up amount of credits that will be purchased (minimum $5)." and "The maximum total
    value of top-ups that are allowed per month."
- https://docs.x.ai/developers/rest-api-reference/management/billing:
  - "Set the postpaid monthly spending limit of a team. ... Note this will not limit the amount of prepaid
    credit usage, and prepaid credits will always be consumed before accruing postpaid usage. To use only
    prepaid credits, you can set this limit to 0."
- https://docs.x.ai/developers/faq/billing:
  - "The amount is either deducted from your available prepaid credits or added to your monthly invoice if
    credits are exhausted."
- https://docs.x.ai/developers/cost-tracking:
  - "This is the actual amount billed ... inclusive of all token costs and server-side tool invocation
    costs."
  - "1 USD = 10,000,000,000 ticks"
- https://docs.x.ai/developers/tools/x-search:
  - "X Search is billed at $5 per 1k posts fetched and $10 per 1k user profiles fetched, in addition to
    token costs"
  - "the model decides which of the functions below to call, and how often"
- Responses API reference (mirror of docs.x.ai /developers/rest-api-reference/inference/responses):
  - `max_output_tokens`: "Defaults to 128,000 when unset"
  - `max_turns`: "Maximum number of agentic tool calling turns allowed for this request."
