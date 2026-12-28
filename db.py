"""SQLite ledger and zero-dependency YAML loader for the 8-agent trading desk."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DESK_ROOT = Path(__file__).resolve().parent
DATA_DIR = DESK_ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
DEFAULT_DB_PATH = DATA_DIR / "desk.db"
SETTINGS_PATH = DESK_ROOT / "settings.yaml"
KILL_FILE = DESK_ROOT / "KILL"


def _parse_scalar(val: str) -> Any:
    v = val.strip()
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    low = v.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~", ""):
        return None
    try:
        if "." in v or "e" in low:
            return float(v)
        return int(v)
    except ValueError:
        return v


_ENV_SETTING_OVERRIDES = {
    "hl_address": "HL_WALLET_ADDRESS",
    "solana_hot_wallet_address": "SOLANA_HOT_WALLET_ADDRESS",
}


def _env_value(name: str) -> str:
    """Read a value from os.environ, falling back to DESK_ROOT/.env (never logged)."""
    v = os.environ.get(name, "").strip()
    if v:
        return v
    env_file = DESK_ROOT / ".env"
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _apply_env_overrides(root: Dict[str, Any]) -> None:
    """Public wallet addresses live in env vars, not in the tracked settings.yaml."""
    for key, env_name in _ENV_SETTING_OVERRIDES.items():
        v = _env_value(env_name)
        if v:
            root[key] = v
        elif root.get(key) is None:
            root[key] = ""


def load_settings(path: Path = SETTINGS_PATH) -> Dict[str, Any]:
    """Minimal, deterministic YAML loader supporting nested mappings & inline scalars."""
    text = Path(path).read_text(encoding="utf-8")
    root: Dict[str, Any] = {}
    stack: List[tuple[int, Dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if ":" not in stripped:
            continue
        key, rest = stripped.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if rest == "":
            child: Dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_scalar(rest)
    _apply_env_overrides(root)
    return root


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    lane TEXT NOT NULL,
    symbol TEXT NOT NULL,
    mint TEXT,
    bar_ts INTEGER NOT NULL,
    close_price REAL NOT NULL,
    breakout_high REAL NOT NULL,
    rel_vol REAL NOT NULL,
    spread_bp REAL NOT NULL,
    depth_ratio REAL NOT NULL,
    rank_score REAL NOT NULL,
    status TEXT NOT NULL,
    first_fail TEXT,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    lane TEXT NOT NULL,
    symbol TEXT NOT NULL,
    group_name TEXT NOT NULL,
    side TEXT NOT NULL,
    trigger_price REAL NOT NULL,
    worst_entry REAL NOT NULL,
    stop_price REAL NOT NULL,
    target_price REAL NOT NULL,
    r_unit REAL NOT NULL,
    qty REAL NOT NULL,
    notional_usd REAL NOT NULL,
    risk_usd REAL NOT NULL,
    risk_pct REAL NOT NULL,
    cost_bp REAL NOT NULL,
    rule_hash TEXT NOT NULL,
    expiry_bar_ts INTEGER NOT NULL,
    status TEXT NOT NULL,
    decision_reason TEXT,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cloid TEXT NOT NULL UNIQUE,
    ticket_id TEXT NOT NULL,
    ts REAL NOT NULL,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    reduce_only INTEGER NOT NULL DEFAULT 0,
    limit_price REAL NOT NULL,
    qty REAL NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    avg_fill_price REAL,
    status TEXT NOT NULL,
    venue_order_id TEXT,
    error TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    cloid TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    price REAL NOT NULL,
    fee_usd REAL NOT NULL DEFAULT 0.0,
    slippage_bp REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    opened_at REAL NOT NULL,
    closed_at REAL,
    lane TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    group_name TEXT NOT NULL,
    side TEXT NOT NULL,
    entry_price REAL NOT NULL,
    stop_price REAL NOT NULL,
    target_price REAL NOT NULL,
    r_unit REAL NOT NULL,
    qty REAL NOT NULL,
    notional_usd REAL NOT NULL,
    risk_usd REAL NOT NULL,
    risk_pct REAL NOT NULL,
    bars_held INTEGER NOT NULL DEFAULT 0,
    max_bars INTEGER NOT NULL DEFAULT 12,
    stop_cloid TEXT,
    rule_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_reason TEXT,
    exit_price REAL,
    gross_pnl_usd REAL NOT NULL DEFAULT 0.0,
    fees_usd REAL NOT NULL DEFAULT 0.0,
    funding_usd REAL NOT NULL DEFAULT 0.0,
    slippage_usd REAL NOT NULL DEFAULT 0.0,
    net_pnl_usd REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    agent TEXT NOT NULL,
    level TEXT NOT NULL,
    event_type TEXT NOT NULL,
    symbol TEXT,
    message TEXT NOT NULL,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    lane TEXT NOT NULL,
    symbol TEXT NOT NULL,
    size_usd REAL NOT NULL,
    ask_vwap REAL,
    bid_vwap REAL,
    spread_bp REAL NOT NULL,
    book_impact_bp REAL NOT NULL,
    fees_bp REAL NOT NULL,
    funding_bp REAL NOT NULL DEFAULT 0.0,
    total_cycle_bp REAL NOT NULL,
    passed INTEGER NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS heartbeats (
    agent TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    status TEXT NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS tax_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tax_year INTEGER NOT NULL,
    mode TEXT NOT NULL,
    position_id TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    lane TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    tax_bucket TEXT NOT NULL,
    opened_at REAL NOT NULL,
    closed_at REAL NOT NULL,
    holding_days REAL NOT NULL,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    gross_pnl_usd REAL NOT NULL,
    fees_usd REAL NOT NULL,
    funding_usd REAL NOT NULL,
    slippage_usd REAL NOT NULL,
    net_pnl_usd REAL NOT NULL,
    usd_eur_rate REAL NOT NULL,
    fx_source TEXT NOT NULL,
    gross_pnl_eur REAL NOT NULL,
    fees_eur REAL NOT NULL,
    net_pnl_eur REAL NOT NULL,
    tax_delta_eur REAL NOT NULL,
    bucket_ytd_net_eur REAL NOT NULL,
    bucket_ytd_tax_eur REAL NOT NULL,
    note TEXT,
    UNIQUE(position_id, event_kind, closed_at)
);

CREATE INDEX IF NOT EXISTS idx_tax_ledger_ym ON tax_ledger(tax_year, mode, tax_bucket);
CREATE INDEX IF NOT EXISTS idx_tax_ledger_pos ON tax_ledger(position_id, event_kind);

CREATE TABLE IF NOT EXISTS payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    mode TEXT NOT NULL,
    venue TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    amount_native REAL,
    asset TEXT NOT NULL,
    destination TEXT NOT NULL,
    status TEXT NOT NULL,
    tx_sig TEXT,
    note TEXT
);
"""


class DeskDB:
    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
        except Exception:
            pass
        return conn

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
            if "wallet_snap_json" not in cols:
                conn.execute("ALTER TABLE positions ADD COLUMN wallet_snap_json TEXT")
            for col, ddl in (("initial_stop_price", "REAL"), ("peak_price", "REAL"),
                             ("trailing_active", "INTEGER NOT NULL DEFAULT 0"),
                             ("partial_taken", "INTEGER NOT NULL DEFAULT 0")):
                if col not in cols:
                    conn.execute(f"ALTER TABLE positions ADD COLUMN {col} {ddl}")

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(value), time.time()),
            )

    def log_event(
        self,
        agent: str,
        event_type: str,
        message: str,
        level: str = "INFO",
        symbol: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO events(ts, agent, level, event_type, symbol, message, payload_json) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    agent,
                    level,
                    event_type,
                    symbol,
                    message,
                    json.dumps(payload) if payload is not None else None,
                ),
            )

    def heartbeat(self, agent: str, status: str = "OK", detail: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO heartbeats(agent, ts, status, detail) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(agent) DO UPDATE SET ts=excluded.ts, status=excluded.status, detail=excluded.detail",
                (agent, time.time(), status, detail),
            )


    def record_payout(
        self,
        *,
        mode: str,
        venue: str,
        amount_usd: float,
        amount_native: Optional[float],
        asset: str,
        destination: str,
        status: str,
        tx_sig: Optional[str] = None,
        note: Optional[str] = None,
        ts: Optional[float] = None,
    ) -> int:
        with self.connect() as conn:
            return record_payout(
                conn,
                mode=mode,
                venue=venue,
                amount_usd=amount_usd,
                amount_native=amount_native,
                asset=asset,
                destination=destination,
                status=status,
                tx_sig=tx_sig,
                note=note,
                ts=ts,
            )

    def get_recent_payouts(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            return get_recent_payouts(conn, limit=limit)

    def get_total_swept_usd(self, mode: Optional[str] = None) -> float:
        with self.connect() as conn:
            return get_total_swept_usd(conn, mode=mode)


def record_payout(
    conn: sqlite3.Connection,
    *,
    mode: str,
    venue: str,
    amount_usd: float,
    amount_native: Optional[float],
    asset: str,
    destination: str,
    status: str,
    tx_sig: Optional[str] = None,
    note: Optional[str] = None,
    ts: Optional[float] = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO payouts(ts, mode, venue, amount_usd, amount_native, asset, destination, status, tx_sig, note)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            float(ts if ts is not None else time.time()),
            str(mode).upper(),
            str(venue).upper(),
            float(amount_usd),
            (float(amount_native) if amount_native is not None else None),
            str(asset).upper(),
            str(destination),
            str(status).upper(),
            tx_sig,
            note,
        ),
    )
    return int(cur.lastrowid or 0)


def get_recent_payouts(conn: sqlite3.Connection, limit: int = 20) -> List[Dict[str, Any]]:
    try:
        rows = conn.execute(
            """
            SELECT id, ts, mode, venue, amount_usd, amount_native, asset, destination, status, tx_sig, note
            FROM payouts
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def get_total_swept_usd(conn: sqlite3.Connection, mode: Optional[str] = None) -> float:
    try:
        if mode:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(amount_usd), 0.0)
                FROM payouts
                WHERE UPPER(mode) = ? AND UPPER(status) IN ('SIMULATED', 'SUBMITTED', 'CONFIRMED')
                """,
                (str(mode).upper(),),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(amount_usd), 0.0)
                FROM payouts
                WHERE UPPER(status) IN ('SIMULATED', 'SUBMITTED', 'CONFIRMED')
                """
            ).fetchone()
        return float(row[0] or 0.0) if row else 0.0
    except sqlite3.OperationalError:
        return 0.0


# Optional entry filters (post-10-spec). Each is OFF unless explicitly enabled in settings.yaml
# under optional_entry_filters. Legacy scout keys (perp_htf_trend_filter, reject_late_breakouts) are honoured
# only when the optional_entry_filters block does not define the toggle.
OPTIONAL_ENTRY_FILTERS = (
    "perp_htf_trend_filter", "use_btc_htf_trend_gate", "use_short_pullback_ema",
    "use_perp_adx_chop_filter", "use_perp_anti_wick_filter",
    "reject_late_breakouts", "use_perp_min_breakout_bp", "use_perp_min_body_ratio",
    "use_perp_min_close_strength", "use_perp_max_adverse_funding", "use_meme_max_insiders_filter",
    "use_meme_max_top1_filter", "use_meme_buy_ratio_filter", "use_meme_pool_age_filter", "use_meme_vol_1h_filter",
    "use_meme_max_chase_filter", "use_meme_confluence_filter", "use_meme_rebuy_cooldown",
    "use_perp_fresh_signal_only",
    "use_perp_tight_slippage",
)
# Core safety toggles default ON when omitted.
CORE_DEFAULT_ON = ("use_rugcheck_no_danger", "use_token2022_extension_filter")


def opt_filter(settings: Dict[str, Any], name: str) -> bool:
    block = (settings or {}).get("optional_entry_filters")
    if isinstance(block, dict) and name in block:
        return bool(block[name])
    if name in CORE_DEFAULT_ON:
        return True
    if name in ("perp_htf_trend_filter", "reject_late_breakouts") and not isinstance(block, dict):
        legacy = ((settings or {}).get("scout") or {}).get(name)
        if legacy is not None:
            return bool(legacy)
    return False


# ---------------------------------------------------------------------------
# Live HUD strategy overrides (persisted in desk.db meta table so container
# restarts keep operator settings and settings.yaml stays clean for git pull).
# ---------------------------------------------------------------------------
STRATEGY_OVERRIDES_META_KEY = "strategy_overrides_json"

# Maps allowlisted override key -> (section_name, value_kind).
# Core safety gates (mode, hard stops, Risk Governor, Cost Gate, RugCheck,
# Token-2022, German tax ledger) are deliberately excluded and non-overridable.
STRATEGY_OVERRIDE_SCHEMA: Dict[str, tuple[str, str]] = {
    "perp_allow_shorts": ("scout", "bool"),
    "perp_timeframe": ("scout", "timeframe"),
    "preceding_bars": ("scout", "int"),
    "perp_stop_min_pct": ("scout", "float"),
    "perp_stop_max_pct": ("scout", "float"),
    "perp_atr_stop_mult": ("scout", "float"),
    "time_bars": ("exits", "int"),
    "stop_loss_r": ("perp_exit", "float"),
    "take_profit_r": ("perp_exit", "float"),
    "breakeven_r": ("perp_exit", "float"),
    "trail_activation_r": ("perp_exit", "float"),
    "early_trail_r": ("perp_exit", "float"),
    "runner_trail_r": ("perp_exit", "float"),
    "tight_trail_distance_r": ("perp_exit", "float"),
    "perp_htf_trend_filter": ("optional_entry_filters", "bool"),
    "use_btc_htf_trend_gate": ("optional_entry_filters", "bool"),
    "use_short_pullback_ema": ("optional_entry_filters", "bool"),
    "use_perp_adx_chop_filter": ("optional_entry_filters", "bool"),
    "use_perp_anti_wick_filter": ("optional_entry_filters", "bool"),
    "use_perp_tight_slippage": ("optional_entry_filters", "bool"),
    "profit_aware_time_exit": ("perp_exit", "bool"),
    "use_extended_5m_time_stop": ("perp_exit", "bool"),
    "use_fee_covered_breakeven": ("perp_exit", "bool"),
    "use_midway_risk_reduction": ("perp_exit", "bool"),
    "use_failed_breakout_exit": ("perp_exit", "bool"),
    "use_early_stall_exit": ("perp_exit", "bool"),
}


def _coerce_override_value(key: str, raw: Any) -> tuple[bool, Any]:
    spec = STRATEGY_OVERRIDE_SCHEMA.get(key)
    if not spec:
        return False, None
    _, kind = spec
    if kind == "bool":
        if isinstance(raw, bool):
            return True, raw
        return False, None
    if kind == "timeframe":
        val = str(raw or "").strip().lower()
        if val in ("15m", "5m"):
            return True, val
        return False, None
    if kind == "int":
        if isinstance(raw, bool):
            return False, None
        try:
            iv = int(raw)
        except (TypeError, ValueError):
            return False, None
        if key == "preceding_bars" and not (5 <= iv <= 60):
            return False, None
        if key == "time_bars" and not (4 <= iv <= 96):
            return False, None
        return True, iv
    if kind == "float":
        if isinstance(raw, bool):
            return False, None
        try:
            fv = float(raw)
        except (TypeError, ValueError):
            return False, None
        if key == "perp_stop_min_pct" and not (0.002 <= fv <= 0.05):
            return False, None
        if key == "perp_stop_max_pct" and not (0.005 <= fv <= 0.15):
            return False, None
        if key == "perp_atr_stop_mult" and not (0.5 <= fv <= 6.0):
            return False, None
        if key == "stop_loss_r" and not (0.25 <= fv <= 1.0):
            return False, None
        if key == "take_profit_r" and not (fv == 0.0 or 0.5 <= fv <= 10.0):
            return False, None
        if key in ("breakeven_r", "trail_activation_r", "early_trail_r", "runner_trail_r", "tight_trail_distance_r") and not (0.1 <= fv <= 5.0):
            return False, None
        return True, fv
    return False, None


def get_strategy_overrides(db_or_meta: Any) -> Dict[str, Any]:
    """Read and sanitize persisted strategy overrides from a DeskDB or meta dict."""
    raw_val: Any = None
    if isinstance(db_or_meta, DeskDB):
        raw_val = db_or_meta.get_meta(STRATEGY_OVERRIDES_META_KEY, "")
    elif isinstance(db_or_meta, dict):
        if STRATEGY_OVERRIDES_META_KEY in db_or_meta:
            raw_val = db_or_meta.get(STRATEGY_OVERRIDES_META_KEY, "")
        else:
            raw_val = db_or_meta
    if isinstance(raw_val, str):
        if not raw_val.strip():
            return {}
        try:
            parsed = json.loads(raw_val)
        except Exception:
            return {}
    elif isinstance(raw_val, dict):
        parsed = raw_val
    else:
        return {}
    if not isinstance(parsed, dict):
        return {}
    cleaned: Dict[str, Any] = {}
    for k, v in parsed.items():
        ok, coerced = _coerce_override_value(str(k), v)
        if ok:
            cleaned[str(k)] = coerced
    return cleaned


def apply_strategy_overrides(
    settings: Dict[str, Any],
    db_or_meta: Any,
    *,
    base_settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Overlay allowlisted DB strategy overrides onto settings IN-PLACE.

    Mutating nested dicts in-place preserves references held by agents
    (e.g. ScoutAgent.cfg = settings['scout']). When base_settings is provided,
    all overridable keys are first reset to base_settings so clearing overrides
    reverts cleanly without restarting Docker.
    """
    if base_settings is not None:
        for key, (section, _) in STRATEGY_OVERRIDE_SCHEMA.items():
            base_sec = base_settings.get(section)
            target_sec = settings.setdefault(section, {})
            if isinstance(base_sec, dict) and key in base_sec:
                target_sec[key] = base_sec[key]
            elif key in target_sec:
                del target_sec[key]

    overrides = get_strategy_overrides(db_or_meta)
    for key, val in overrides.items():
        section, _ = STRATEGY_OVERRIDE_SCHEMA[key]
        target_sec = settings.setdefault(section, {})
        target_sec[key] = val
    return settings


def load_settings_with_overrides(db_or_meta: Any, path: Path = SETTINGS_PATH) -> Dict[str, Any]:
    """Load settings.yaml and apply persisted DB strategy overrides."""
    cfg = load_settings(path=path)
    return apply_strategy_overrides(cfg, db_or_meta)

