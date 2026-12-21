# ledger.py
# the desk's memory: one SQLite file (WAL). positions, fills, exit requests, checks, X calls,
# health and observations. every position change commits together with its trade row.
# network calls never happen inside write() blocks.
import contextlib, csv, json, os, sqlite3, threading, time
import config, settings
from util import dumps

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT NOT NULL, symbol TEXT, mode TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('open','closing','closed')),
  opened_at REAL NOT NULL, closed_at REAL, decimals INTEGER NOT NULL,
  qty0_raw TEXT NOT NULL, qty_raw TEXT NOT NULL, cost_usd REAL NOT NULL, entry_price REAL NOT NULL,
  peak REAL NOT NULL, took INTEGER NOT NULL DEFAULT 0, trimmed_on_fade INTEGER NOT NULL DEFAULT 0,
  mark_price REAL, mark_at REAL, valuation TEXT NOT NULL DEFAULT 'priced',
  pulse TEXT NOT NULL DEFAULT 'unknown', pulse_at REAL, pulse_valid_until REAL,
  pool_address TEXT NOT NULL, pool_dex TEXT, pool_quote TEXT, liq0 REAL NOT NULL,
  pool_status TEXT NOT NULL DEFAULT 'ok', pool_missing_ticks INTEGER NOT NULL DEFAULT 0,
  creator TEXT NOT NULL, dev_armed INTEGER NOT NULL, dev0_raw TEXT NOT NULL, dev0_pct REAL NOT NULL,
  dev_accounts TEXT NOT NULL, cohort TEXT NOT NULL, cohort0_sum TEXT NOT NULL, supply_raw TEXT NOT NULL,
  snapshot_slot INTEGER, snapshot_at REAL, commitment TEXT,
  last_wallet_slot INTEGER, last_wallet_ok REAL, last_market_ok REAL,
  wallet_gaps INTEGER NOT NULL DEFAULT 0, market_gaps INTEGER NOT NULL DEFAULT 0,
  max_wallet_gap REAL NOT NULL DEFAULT 0, max_market_gap REAL NOT NULL DEFAULT 0,
  x_read TEXT, entry_check_id INTEGER, entry_evidence TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_position_per_mint ON positions(mint) WHERE status != 'closed';
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, mint TEXT, symbol TEXT,
  time REAL NOT NULL, action TEXT NOT NULL CHECK(action IN ('open','partial','close')),
  qty_raw TEXT NOT NULL, usd REAL NOT NULL, price REAL NOT NULL, pnl REAL NOT NULL, reason TEXT,
  request_id INTEGER, fill_ref TEXT NOT NULL UNIQUE, mode TEXT NOT NULL, method TEXT,
  assumptions TEXT, quote TEXT, exec_cost_usd REAL);
CREATE TABLE IF NOT EXISTS exit_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, mint TEXT, symbol TEXT,
  created_at REAL NOT NULL, reason TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('full','partial')),
  frac REAL NOT NULL, qty_req_raw TEXT NOT NULL, qty_filled_raw TEXT NOT NULL DEFAULT '0',
  status TEXT NOT NULL CHECK(status IN ('pending','partially_filled','filled','superseded','cancelled')),
  mode TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_attempt REAL, last_error TEXT,
  unresolved INTEGER NOT NULL DEFAULT 0, decision_slot INTEGER, detail TEXT, dedupe_key TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS entry_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT NOT NULL, symbol TEXT, created_at REAL NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','filled','cancelled')), payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, mint TEXT NOT NULL, symbol TEXT,
  stage TEXT, verdict TEXT, confidence REAL, reason TEXT, reason_class TEXT, retry_after REAL,
  source TEXT, grok_call_id INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS checks_mint ON checks(mint, time);
CREATE TABLE IF NOT EXISTS grok_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, job TEXT NOT NULL, status TEXT NOT NULL,
  http_status INTEGER, request_id TEXT, response_id TEXT, model TEXT, cost_ticks INTEGER,
  usage TEXT, x_posts INTEGER, error TEXT, finished_at REAL);
CREATE TABLE IF NOT EXISTS social_reads(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, job TEXT NOT NULL, mint TEXT,
  position_id INTEGER, grok_call_id INTEGER, result TEXT, valid INTEGER, sample_posts_last_hour INTEGER,
  sample_posts_hour_before INTEGER, evidence TEXT, note TEXT, valid_until REAL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, position_id INTEGER, mint TEXT,
  kind TEXT NOT NULL, severity TEXT NOT NULL, message TEXT NOT NULL, data TEXT,
  delivered INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, position_id INTEGER NOT NULL,
  kind TEXT NOT NULL, ok INTEGER NOT NULL, slot INTEGER, data TEXT);
CREATE INDEX IF NOT EXISTS obs_pos ON observations(position_id, kind, time);
CREATE TABLE IF NOT EXISTS health(
  source TEXT PRIMARY KEY, last_ok REAL, last_err REAL, err_msg TEXT,
  failures INTEGER NOT NULL DEFAULT 0, degraded_since REAL);
CREATE TABLE IF NOT EXISTS post_exit_obs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER NOT NULL UNIQUE, position_id INTEGER,
  mint TEXT, exit_time REAL NOT NULL, exit_price REAL, due_at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', observed_at REAL, price REAL, attempts INTEGER NOT NULL DEFAULT 0,
  pool_address TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS job_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL UNIQUE, job TEXT NOT NULL,
  started_at REAL NOT NULL, finished_at REAL,
  status TEXT NOT NULL CHECK(status IN ('running','ok','fail','skipped')),
  error TEXT, summary TEXT, host TEXT, pid INTEGER, trigger TEXT);
CREATE INDEX IF NOT EXISTS job_runs_job ON job_runs(job, started_at);
CREATE TABLE IF NOT EXISTS source_checks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, provider TEXT NOT NULL,
  ok INTEGER NOT NULL, scope TEXT NOT NULL DEFAULT 'provider', http_status INTEGER, error TEXT,
  context TEXT, mint TEXT, retry_until REAL, latency_ms INTEGER);
CREATE INDEX IF NOT EXISTS source_checks_p ON source_checks(provider, time);
"""

_local = threading.local()


HERE = os.path.dirname(os.path.abspath(__file__))


def path():
    p = settings.get("DB_PATH")
    return p if os.path.isabs(p) else os.path.join(HERE, p)


def connect(p=None) -> sqlite3.Connection:
    p = p or path()
    key = os.path.abspath(p)
    cache = getattr(_local, "conns", None)
    if cache is None:
        cache = _local.conns = {}
    if key in cache:
        return cache[key]
    c = sqlite3.connect(p, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(positions)")}
    if "coverage" not in cols:     # additive column: entry-time tripwire coverage, JSON
        c.execute("ALTER TABLE positions ADD COLUMN coverage TEXT")
    gcols = {r[1] for r in c.execute("PRAGMA table_info(grok_calls)")}
    if "reserve_usd" not in gcols:   # additive: amount reserved before the call was sent
        c.execute("ALTER TABLE grok_calls ADD COLUMN reserve_usd REAL")
    for col, typ in (("pid", "INTEGER"), ("lease_until", "REAL")):   # additive: execution lease
        if col not in gcols:
            try:
                c.execute(f"ALTER TABLE grok_calls ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError as e:   # another process added it first
                if "duplicate column" not in str(e):
                    raise
    jcols = {r[1] for r in c.execute("PRAGMA table_info(job_runs)")}
    if "routine_id" not in jcols:    # additive: which hosted routine invoked the job (None = not a routine)
        try:
            c.execute("ALTER TABLE job_runs ADD COLUMN routine_id TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    cache[key] = c
    _migrate(c)
    return c


def reset_cache():
    for c in (getattr(_local, "conns", None) or {}).values():
        c.close()
    _local.conns = {}


@contextlib.contextmanager
def write(c=None):
    """BEGIN IMMEDIATE: takes the write lock up front so a concurrent job can't interleave."""
    c = c or connect()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        c.execute("ROLLBACK")
        raise
    else:
        c.execute("COMMIT")


def q(sql, args=(), c=None):
    return [dict(r) for r in (c or connect()).execute(sql, args).fetchall()]


def q1(sql, args=(), c=None):
    r = (c or connect()).execute(sql, args).fetchone()
    return dict(r) if r else None


def meta(key, default=None, c=None):
    r = q1("SELECT value FROM meta WHERE key=?", (key,), c)
    return r["value"] if r else default


def set_meta(c, key, value):
    c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, str(value)))


def event(c, kind, message, severity="info", position_id=None, mint=None, data=None):
    c.execute("INSERT INTO events(time,position_id,mint,kind,severity,message,data) VALUES(?,?,?,?,?,?,?)",
              (time.time(), position_id, mint, kind, severity, message, dumps(data) if data is not None else None))


# ---------------------------------------------------------------- migration
def _migrate(c):
    """one-time import of the article's flat files, if any existed before the ledger.
    originals are kept, renamed *.pre-ledger, never deleted."""
    if meta("schema_version", c=c):
        return
    with write(c):
        if meta("schema_version", c=c):
            return
        notes = []
        files = {"positions": config.POSITIONS, "trades": config.TRADES, "checks": config.CHECKS,
                 "costs": config.COSTS, "pending": config.PENDING}
        base = os.path.dirname(os.path.abspath(path()))
        for name, fn in files.items():
            fp = os.path.join(base, fn)
            if not os.path.exists(fp):
                continue
            if name == "checks":
                for r in csv.DictReader(open(fp)):
                    c.execute("INSERT INTO checks(time,mint,symbol,stage,verdict,confidence,reason,reason_class,source,detail)"
                              " VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (_t(r.get("time")), r.get("mint"), r.get("symbol"), r.get("stage"), r.get("verdict"),
                               _f(r.get("confidence")), r.get("reason"), "imported", "import", dumps(r)))
            elif name == "costs":
                for r in csv.DictReader(open(fp)):
                    c.execute("INSERT INTO grok_calls(time,job,status,cost_ticks,x_posts,error) VALUES(?,?,?,?,?,?)",
                              (_t(r.get("time")), r.get("job"), "imported",
                               round(float(r["usd"]) * 1e10) if _f(r.get("usd")) is not None else None,
                               int(r["x_posts"]) if str(r.get("x_posts", "")).isdigit() else None,
                               "imported from costs.csv (article logged missing cost as 0; treat as lower bound)"))
            elif name == "trades":
                for i, r in enumerate(csv.DictReader(open(fp))):
                    c.execute("INSERT INTO trades(position_id,mint,symbol,time,action,qty_raw,usd,price,pnl,reason,"
                              "fill_ref,mode,method) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (-1, r.get("mint"), r.get("symbol"), _t(r.get("time")), r.get("action"), "0",
                               _f(r.get("usd")) or 0, 0, _f(r.get("pnl")) or 0, r.get("reason"),
                               f"import:trades.csv:{i}", "imported", "article_csv"))
            else:  # positions.json / pending.json: kept as files, flagged for manual review
                notes.append(f"{fn} present; not auto-imported (no raw amounts / pool pin). review by hand")
            os.rename(fp, fp + ".pre-ledger")
            notes.append(f"imported {fn} -> renamed {fn}.pre-ledger")
        set_meta(c, "schema_version", 1)
        set_meta(c, "created_at", time.time())
        set_meta(c, "migration_notes", "; ".join(notes) or "no pre-ledger files found; nothing imported")


def _t(s):
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M"))
    except Exception:
        return time.time()


def _f(s):
    try:
        return float(s)
    except Exception:
        return None


# ---------------------------------------------------------------- exports
def export(outdir=None):
    """CSV/JSON views of the ledger, rewritten atomically. the DB is the record; these are for reading."""
    c = connect()
    outdir = outdir or os.path.join(os.path.dirname(os.path.abspath(path())), "exports")
    os.makedirs(outdir, exist_ok=True)

    def dump_csv(name, rows):
        tmp = os.path.join(outdir, name + ".tmp")
        with open(tmp, "w", newline="") as f:
            if rows:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
        os.replace(tmp, os.path.join(outdir, name))

    dump_csv("trades.csv", q("SELECT * FROM trades ORDER BY id", c=c))
    dump_csv("checks.csv", q("SELECT * FROM checks ORDER BY id", c=c))
    dump_csv("costs.csv", q("SELECT * FROM grok_calls ORDER BY id", c=c))
    dump_csv("exit_requests.csv", q("SELECT * FROM exit_requests ORDER BY id", c=c))
    dump_csv("post_exit_obs.csv", q("SELECT * FROM post_exit_obs ORDER BY id", c=c))
    pos = q("SELECT * FROM positions WHERE status!='closed' ORDER BY id", c=c)
    tmp = os.path.join(outdir, "positions.json.tmp")
    json.dump({p["mint"]: p for p in pos}, open(tmp, "w"), indent=2)
    os.replace(tmp, os.path.join(outdir, "positions.json"))
    return outdir
