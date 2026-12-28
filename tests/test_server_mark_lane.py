"""Regression: Hyperliquid perp mids must never mark a Solana meme sharing the ticker."""
import os, sys, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import pytest
import server
from db import DeskDB


def _ins(d, pid, lane, symbol, entry, stop, target, qty):
    with d.connect() as c:
        c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                     target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd)
                     VALUES (?,?,?,?,?,?,?,'LONG',?,?,?,?,?,?,?,0.01,0,12,'h','OPEN',0,0)""",
                  (pid, "t-" + pid, time.time(), lane, "hyperliquid" if lane == "perp" else "solana", symbol, lane,
                   entry, stop, target, abs(entry - stop), qty, entry * qty, abs(entry - stop) * qty))


@pytest.fixture
def state_fn(tmp_path, monkeypatch):
    dbp = tmp_path / "desk.db"
    d = DeskDB(str(dbp)); d.init_schema()
    _ins(d, "meme1", "meme", "WIF", 0.001, 0.0008, 0.002, 300000.0)
    _ins(d, "perp1", "perp", "WIF", 1.0, 0.9, 1.3, 100.0)
    monkeypatch.setattr(server, "DB_PATH", dbp)

    def run(mids):
        monkeypatch.setattr(server, "get_cached_mids",
                            lambda: {"mids": dict(mids), "updated_at": time.time(), "ok": True})
        return server.build_live_state()
    return run


def test_meme_not_marked_by_perp_mid(state_fn):
    flat = state_fn({})
    st = state_fn({"WIF": 1.50})
    pos = {p["id"]: p for p in st["positions"]}
    meme, perp = pos["meme1"], pos["perp1"]
    assert meme["mark_live"] is False
    assert meme["mark_price"] == pytest.approx(0.001)
    assert meme["unrealized_pnl"] == pytest.approx(0.0)
    assert perp["mark_live"] is True
    assert perp["mark_price"] == pytest.approx(1.5)
    assert perp["unrealized_pnl"] == pytest.approx(50.0)
    assert st["unrealized_pnl"] == pytest.approx(50.0)
    # equity uses net P&L: the 4.5bp exit fee grows with the $50 move
    assert st["equity"] - flat["equity"] == pytest.approx(50.0 - 50.0 * 0.00045, abs=1e-3)
