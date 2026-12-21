# settings.py
# ONE place for every operational default the article did not define.
# config.py is the source of truth and is only edited when the owner asks in chat.
# Each name below is read as getattr(config, NAME, DEFAULT): adding the same name
# to config.py overrides the default here. Trading numbers (ticket, limits, door,
# exits) are NOT here; they stay in config.py exactly as written.
import config

USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
WSOL = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

# ---------------- BEGIN OPERATIONAL DEFAULTS (proposed config.py additions) ----------------
DEFAULTS = {
    # storage / process
    "DB_PATH": "desk.db",                 # SQLite ledger (WAL). CSV/JSON files are exports of it
    "RUN_DIR": "run",                     # pid, lock, heartbeat, daemon log
    "FUNDING_FILE": "run/funding.json",   # paid-research gate (funding.py); missing = AWAITING_FUNDING
    # watcher cadence and health
    "WATCH_EVERY_SEC": 20,                # article cadence
    "RPC_COMMITMENT": "confirmed",
    "HTTP_CONNECT_TIMEOUT_SEC": 5,
    "RPC_TIMEOUT_SEC": 8,
    "DEXSCREENER_TIMEOUT_SEC": 8,
    "RUGCHECK_TIMEOUT_SEC": 20,
    "QUOTE_TIMEOUT_SEC": 8,
    "XAI_TIMEOUT_SEC": 120,
    "SOURCE_DEADLINE_SEC": 15,            # wallet / market task hard deadline inside one cycle
    "HEARTBEAT_STALE_SEC": 90,            # watchdog restarts and entries block past this
    "RPC_HEALTH_MAX_AGE_SEC": 120,        # entries need a wallet read this recent
    "MARKET_HEALTH_MAX_AGE_SEC": 180,     # entries need a market read this recent (when holding)
    "PRICE_STALE_SEC": 60,                # older marks are reported stale, never used for rules
    "MAX_SLOT_SKEW": 150,                 # ~60s; reads further apart are not treated as one snapshot
    "POOL_MISSING_CONFIRM_TICKS": 2,      # pinned pool absent this many ticks in a row -> signal
    "MAX_OWNER_REFRESH_PER_CYCLE": 20,    # bounded getTokenAccountsByOwner calls per cycle
    "GAP_ALERT_SEC": 60,                  # an observation gap longer than this is counted
    "MIN_COHORT_OWNERS": 10,              # holder snapshot must cover 10 distinct non-pool owners
    # paper execution model
    "QUOTE_URL": "https://lite-api.jup.ag/swap/v1/quote",   # read-only GET, no swap endpoint used
    "QUOTE_SLIPPAGE_BPS": 300,            # passed to the quote request only (not applied as a cost)
    "PAPER_DELAY_HAIRCUT_BPS": 100,       # adverse move during execution delay, applied once on top of quote
    "PAPER_NETWORK_FEE_USD": 0.01,        # signature + priority fee per swap
    "QUOTE_MAX_AGE_SEC": 10,              # a quote older than this at commit is discarded
    "POST_EXIT_OBS_MIN": 60,
    "POST_EXIT_OBS_WINDOW_MIN": 15,       # observation accepted from +60 to +75 min, else 'missing'
    # xAI spend
    "XAI_DAILY_BUDGET_USD": None,         # None = no approved budget -> every paid call is refused
    "XAI_CALL_RESERVE_USD": {"scan": 0.40, "entry": 0.40, "pulse": 0.20, "verify": 0.01},
    "XAI_UNKNOWN_COST_RESERVE_USD": 0.50, # legacy rows without a recorded reserve are counted at this
    "XAI_MAX_IN_FLIGHT": 3,               # at most this many xAI calls outstanding at once (bounds overshoot)
    # evidence requirements for model output
    "ENTRY_MIN_EVIDENCE_POSTS": 2,
    "ENTRY_MIN_DISTINCT_AUTHORS": 2,
    "PULSE_MIN_EVIDENCE_POSTS": 1,
    "PULSE_VALID_MIN": 120,               # a pulse read older than this is 'unknown'
    # article scanner rule, checked in code against the returned evidence (prompt-only while None).
    # None = OFF (current behaviour). Proposed values in proposals/scan_rule_additions.diff: 3 / 2 / 183.
    "SCAN_MIN_DISTINCT_ACCOUNTS": None,   # distinct authors whose cited post contains the mint
    "SCAN_MIN_AGED_ACCOUNTS": None,       # of those, how many must have a known account age >= SCAN_AGED_ACCOUNT_DAYS
    "SCAN_AGED_ACCOUNT_DAYS": None,       # "older than 6 months"; unknown account age never counts as aged
    # discovery retry windows by reason class
    "RETRY_TRANSIENT_MIN": 15,
    "RETRY_TOO_FRESH_MIN": 15,
    "RETRY_CAPACITY_MIN": 30,
    "RETRY_THRESHOLD_HOURS": 6,
    "RETRY_TERMINAL_HOURS": 48,
    "SCAN_MAX_LEADS": 8,                  # article: leads[:8]
    # execution lease for an xAI request: a 'started' call counts as in flight (globally, across midnight and
    # restarts) until it finishes or this many seconds pass; after that it is 'unresolved' (billing unknown,
    # still counted at its reserve for its day, never resubmitted). >= 2x XAI_TIMEOUT_SEC.
    "XAI_LEASE_SEC": 300,
    # source health (dashboard + scan preflight). a provider's last result older than this is STALE.
    "SOURCE_STALE_SEC": {"rpc": 120, "rugcheck": 1800, "dexscreener": 1800, "jupiter": 3600, "xai": 3 * 3600},
    "SCAN_MANDATORY_SOURCES": ["rpc", "rugcheck", "dexscreener"],   # paid discovery is skipped unless all pass
    "RUGCHECK_PROBE_MINT": USDC,         # provider probe mint. BONK/JUP got HTTP 400 "unable to generate report" earlier on 2 Nov and 200 at 20:25 CET: intermittent, cause unknown
    "RATE_LIMIT_DEFAULT_SEC": 60,        # wait after an HTTP 429 that carries no Retry-After
    # supervision
    "SUP_BACKOFF_MAX_SEC": 60,           # restart backoff 1,2,4..60s; reset after a stable run
    "SUP_STABLE_SEC": 300,
    "DASH_PING_EVERY_SEC": 5,
    "DASH_PING_TIMEOUT_SEC": 3,
    "DASH_HUNG_PINGS": 3,                # consecutive failed pings of a live server process -> hung, kill -9
    "JOB_LATE_GRACE_SEC": 900,           # observed-run check: declared cadence + this before 'unverified'
    # time zones
    "RISK_DAY_TZ": "Europe/Berlin",       # daily loss / entry count reset at local midnight
    "REPORT_TZ": "Europe/Berlin",         # 21:30 report
    # token support
    "TOKEN2022_ALLOWED_EXTENSIONS": ["metadataPointer", "tokenMetadata"],
    "ALLOWED_QUOTE_TOKENS": [WSOL, USDC, USDT],
}
# ---------------- END OPERATIONAL DEFAULTS ----------------


def get(name):
    if name not in DEFAULTS:
        raise KeyError(f"unknown setting {name}")
    return getattr(config, name, DEFAULTS[name])
