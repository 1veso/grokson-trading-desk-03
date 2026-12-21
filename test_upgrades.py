"""Verification suite for the 6 upgrades adopted from @explosss1ve's meme-desk build."""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

DESK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DESK_DIR))

from db import DeskDB, load_settings
from feeds import rugcheck_report
from governor import RiskGovernor
from agents.verifier import VerifierAgent
from agents.planner import PlannerAgent
from agents.executor import ExecutorAgent, PaperVenueLedger
from agents.monitor import MonitorAgent
from agents.reporter import ReporterAgent


def main() -> None:
    settings = load_settings()

    # UPGRADE 1: Live RugCheck report + AMM/LOCKER vault filtering + Verifier RugCheck door checks
    rc_bonk = rugcheck_report("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263")
    assert rc_bonk["found"] is True and rc_bonk["rugged"] is False and isinstance(rc_bonk["top10_pct"], float)
    print(f"[UPG 1] Live RugCheck (BONK): found={rc_bonk['found']}, rugged={rc_bonk['rugged']}, top10_excl_amm={rc_bonk['top10_pct']}%, dev={rc_bonk['dev_pct']}%, insiders={rc_bonk['insiders']} -> PASS")

    with tempfile.TemporaryDirectory() as tmpd:
        db = DeskDB(Path(tmpd) / "u.db")
        gov = RiskGovernor(db, settings, kill_file=Path(tmpd) / "KILL")
        ver = VerifierAgent(db, settings)
        plan = PlannerAgent(db, gov, settings)
        exe = ExecutorAgent(db, gov, plan, PaperVenueLedger(), settings)
        mon = MonitorAgent(db, gov, settings)
        rep = ReporterAgent(db, gov, settings)

        fake_dex = {"pairs": [{"baseToken": {"address": "MINT1", "symbol": "TEST"}, "pairAddress": "POOL1", "liquidity": {"usd": 250000, "base": 1000, "quote": 1000}, "pairCreatedAt": (time.time() - 7200) * 1000}]}
        fake_rpc = {"found": True, "mint_authority": None, "freeze_authority": None, "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "decimals": 6, "extensions": []}

        # 404 fresh-is-not-clean -> BLOCK
        r_404 = ver.verify_solana_meme("TEST", "MINT1", dex_data=fake_dex, rpc_data=fake_rpc, rugcheck_data={"found": False, "status_code": 404})
        assert r_404["decision"] == "BLOCK" and r_404["failed_field"] == "rugcheck_indexed"

        # High top-10 concentration -> BLOCK
        r_top10 = ver.verify_solana_meme("TEST", "MINT1", dex_data=fake_dex, rpc_data=fake_rpc, rugcheck_data={"found": True, "rugged": False, "danger": [], "top10_pct": 52.0, "dev_pct": 1.0, "insiders": 0, "lp_locked_pct": 90.0})
        assert r_top10["decision"] == "BLOCK" and r_top10["failed_field"] == "rugcheck_top10_pct"

        # Clean RugCheck -> PASS
        r_ok = ver.verify_solana_meme("TEST", "MINT1", dex_data=fake_dex, rpc_data=fake_rpc, rugcheck_data={"found": True, "rugged": False, "danger": [], "top10_pct": 18.0, "dev_pct": 1.2, "insiders": 0, "lp_locked_pct": 95.0})
        assert r_ok["decision"] == "PASS"
        print("[UPG 2] Verifier RugCheck door (404=BLOCK, top10>35%=BLOCK, clean=PASS) -> PASS")

        # UPGRADE 3 & 4: Meme Wallet Snapshot + Wallets-First Rug Tripwires (DEV_SOLD, HOLDERS_EXIT, LIQUIDITY_PULLED)
        def open_meme(sym: str, snap: dict) -> str:
            tk = plan.build_ticket(sym, "meme", 1.0, 1.003, 0.92, int(time.time() * 1000), 40.0)
            assert gov.reserve_ticket(tk).approved
            res = exe.execute_ticket(tk, fill_price_override=1.0)
            mon.rebuild_state()
            mon.attach_wallet_snapshot(res["position_id"], snap)
            return res["position_id"]

        # 3a. Dev sells 25% of entry balance (armed because dev0_pct=2.5% >= 0.5%) -> DEV_SOLD
        p_dev = open_meme("MDEV", {"mint": "M1", "creator": "C1", "dev0": 1000.0, "dev0_pct": 2.5, "holders0": {"H1": 500.0}, "liq0": 200000.0})
        e_dev = mon.check_meme_tripwires(p_dev, current_price=0.99, current_liq_usd=195000.0, current_dev_bal=750.0, current_holders_bal={"H1": 500.0})
        assert e_dev is not None and e_dev["exit_reason"].startswith("DEV_SOLD")

        # 3b. Top-10 holders peel 25% -> HOLDERS_EXIT
        p_hld = open_meme("MHLD", {"mint": "M2", "creator": "C2", "dev0": 0.0, "dev0_pct": 0.0, "holders0": {"H1": 500.0, "H2": 500.0}, "liq0": 200000.0})
        e_hld = mon.check_meme_tripwires(p_hld, current_price=0.98, current_liq_usd=195000.0, current_dev_bal=0.0, current_holders_bal={"H1": 250.0, "H2": 500.0})
        assert e_hld is not None and e_hld["exit_reason"].startswith("HOLDERS_EXIT")

        # 3c. Liquidity pulled > 30% -> LIQUIDITY_PULLED
        p_liq = open_meme("MLIQ", {"mint": "M3", "creator": "C3", "dev0": 0.0, "dev0_pct": 0.0, "holders0": {"H1": 500.0}, "liq0": 200000.0})
        e_liq = mon.check_meme_tripwires(p_liq, current_price=0.97, current_liq_usd=120000.0, current_dev_bal=0.0, current_holders_bal={"H1": 500.0})
        assert e_liq is not None and e_liq["exit_reason"] == "LIQUIDITY_PULLED"
        print(f"[UPG 3] Meme Rug Tripwires: {e_dev['exit_reason']}, {e_hld['exit_reason']}, {e_liq['exit_reason']} -> PASS")

        # UPGRADE 5: Pre-network guard + Re-entry cooldown (MDEV was just closed -> blocked for 60m)
        cd_block = gov.can_open_symbol("MDEV", "meme")
        assert cd_block is not None and cd_block.startswith("reentry_cooldown:MDEV")
        tk_cd = plan.build_ticket("MDEV", "meme", 1.0, 1.003, 0.92, int(time.time() * 1000), 40.0)
        dec_cd = gov.reserve_ticket(tk_cd)
        assert (not dec_cd.approved) and dec_cd.failing_metric == "reentry_cooldown"
        print(f"[UPG 4] Pre-network & Re-entry Cooldown Guard: {cd_block} -> PASS")

        # UPGRADE 6: Exit-reason attribution
        exits = rep.exit_reason_breakdown()
        assert len(exits) == 3
        print(f"[UPG 5] Exit-Reason Attribution: {exits} -> PASS")

    print("\n=== ALL 6 UPGRADE TESTS PASSED ===")


if __name__ == "__main__":
    main()
