# config.py
# every number on the desk. you retune here and nowhere else.
import os


def env(name, default=None):
    """reads .env so keys never live in code or in the chat."""
    if os.environ.get(name):
        return os.environ[name]
    if os.path.exists(".env"):
        for line in open(".env"):
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"')
    return default


MODEL = "grok-4.7"           # if the API rejects it, check console.x.ai -> Models
PAPER = True                 # fake fills at real prices. flip after a week of reading logs
RPC_URL = env("RPC_URL", "https://api.mainnet-beta.solana.com")

TICKET_USD = 25              # flat, forever. never sized off the last win
MAX_OPEN = 4
MAX_ENTRIES_PER_DAY = 6
DAILY_LOSS_HALT_USD = 50     # realized -$50 today -> no new entries until tomorrow
COOLDOWN_HOURS = 24          # never re-enter a token you just left

ENTRY = {                    # the door. code only, no model
    "max_risk_score": 40,        # rugcheck score_normalised, higher = worse
    "min_lp_locked_pct": 90,     # deepest pool, locked or burned
    "max_top10_pct": 30,         # top 10 holders, pool vaults and lockers removed
    "max_dev_pct": 5,            # creator wallet share of supply
    "max_insiders": 0,
    "min_liquidity_usd": 30000,
    "max_ticket_share": 0.01,    # your $25 is never more than 1% of the pool
    "min_age_min": 30,
    "max_age_hours": 48,
}
MIN_CONFIDENCE = 0.7         # Grok BUY under this = SKIP

WATCH = {                    # the part that sells before the dev does
    "dev_sell_pct": 20,          # dev wallet down 20% from entry -> out, all of it
    "dev_arm_pct": 0.5,          # dev rule only arms if the dev held 0.5%+ of supply at entry
    "holders_peel_pct": 25,      # entry top 10 combined down 25% -> out
    "holders_gone": 3,           # 3 of the entry top 10 fully emptied -> out
    "liq_drop_pct": 30,          # pool liquidity down 30% from entry -> out
}

PULSE = {                    # Grok reading X while you hold
    "every_min": 60,
    "fading_sells": 0.5,         # first "fading" read sells half
}

EXIT = {                     # plain price rules. they fire last
    "stop_pct": -30,
    "take_pct": 80, "take_frac": 0.5,   # +80% sells half
    "trail_pct": 25,                    # after the take: out 25% below the peak
    "time_stop_hours": 6, "time_stop_min_pct": 15,
}

POSITIONS, TRADES, CHECKS, COSTS, PENDING = (
    "positions.json", "trades.csv", "checks.csv", "costs.csv", "pending.json")

# ---- operational additions (append-only; existing strategy lines above unchanged) ----
# storage / process
DB_PATH = "desk.db"  # SQLite ledger (WAL). CSV/JSON files are exports of it
RUN_DIR = "run"  # pid, lock, heartbeat, daemon log
# watcher cadence and health
WATCH_EVERY_SEC = 20  # article cadence
RPC_COMMITMENT = "confirmed"
HTTP_CONNECT_TIMEOUT_SEC = 5
RPC_TIMEOUT_SEC = 8
DEXSCREENER_TIMEOUT_SEC = 8
RUGCHECK_TIMEOUT_SEC = 20
QUOTE_TIMEOUT_SEC = 8
XAI_TIMEOUT_SEC = 120
SOURCE_DEADLINE_SEC = 15  # wallet / market task hard deadline inside one cycle
HEARTBEAT_STALE_SEC = 90  # watchdog restarts and entries block past this
RPC_HEALTH_MAX_AGE_SEC = 120  # entries need a wallet read this recent
MARKET_HEALTH_MAX_AGE_SEC = 180  # entries need a market read this recent (when holding)
PRICE_STALE_SEC = 60  # older marks are reported stale, never used for rules
MAX_SLOT_SKEW = 150  # ~60s; reads further apart are not treated as one snapshot
POOL_MISSING_CONFIRM_TICKS = 2  # pinned pool absent this many ticks in a row -> signal
MAX_OWNER_REFRESH_PER_CYCLE = 20  # bounded getTokenAccountsByOwner calls per cycle
GAP_ALERT_SEC = 60  # an observation gap longer than this is counted
MIN_COHORT_OWNERS = 10  # holder snapshot must cover 10 distinct non-pool owners
# paper execution model
QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"  # read-only GET, no swap endpoint used
QUOTE_SLIPPAGE_BPS = 300  # passed to the quote request only (not applied as a cost)
PAPER_DELAY_HAIRCUT_BPS = 100  # adverse move during execution delay, applied once on top of quote
PAPER_NETWORK_FEE_USD = 0.01  # signature + priority fee per swap
QUOTE_MAX_AGE_SEC = 10  # a quote older than this at commit is discarded
POST_EXIT_OBS_MIN = 60
POST_EXIT_OBS_WINDOW_MIN = 15  # observation accepted from +60 to +75 min, else 'missing'
# xAI spend
XAI_DAILY_BUDGET_USD = 30.0  # PROPOSED: hard daily cap on xAI spend (scan 2h + hourly pulse, max 4 open)
XAI_CALL_RESERVE_USD = {"scan": 0.50, "entry": 0.40, "pulse": 0.25, "verify": 0.01}  # held per call until its real cost arrives
XAI_UNKNOWN_COST_RESERVE_USD = 0.50  # legacy rows without a recorded reserve are counted at this
XAI_MAX_IN_FLIGHT = 3  # at most this many xAI calls outstanding at once (bounds overshoot)
# evidence requirements for model output
ENTRY_MIN_EVIDENCE_POSTS = 2
ENTRY_MIN_DISTINCT_AUTHORS = 2
PULSE_MIN_EVIDENCE_POSTS = 1
PULSE_VALID_MIN = 120  # a pulse read older than this is 'unknown'
# discovery retry windows by reason class
RETRY_TRANSIENT_MIN = 15
RETRY_TOO_FRESH_MIN = 15
RETRY_CAPACITY_MIN = 30
RETRY_THRESHOLD_HOURS = 6
RETRY_TERMINAL_HOURS = 48
SCAN_MAX_LEADS = 8  # article: leads[:8]
# time zones
RISK_DAY_TZ = "Europe/Berlin"  # daily loss / entry count reset at local midnight
REPORT_TZ = "Europe/Berlin"  # 21:30 report
# token support
TOKEN2022_ALLOWED_EXTENSIONS = ["metadataPointer", "tokenMetadata"]
ALLOWED_QUOTE_TOKENS = ["So11111111111111111111111111111111111111112",   # WSOL
                        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
                        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"]  # USDT
# article scanner rule checked in code against returned evidence (only tightens; unknown account age never counts)
SCAN_MIN_DISTINCT_ACCOUNTS = 3  # article: 3 or more DIFFERENT accounts posted the contract address
SCAN_MIN_AGED_ACCOUNTS = 2  # article: at least 2 of those accounts older than 6 months
SCAN_AGED_ACCOUNT_DAYS = 183  # "older than 6 months"
