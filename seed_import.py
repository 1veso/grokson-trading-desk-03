"""Idempotently seed the vetted seed_watch smart wallets from seeds/smart_wallets_seed.json (public addresses only)."""
import json, os, sqlite3, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import smart_wallets

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "desk.db")
SEED = os.path.join(ROOT, "seeds", "smart_wallets_seed.json")

def main() -> int:
    if not os.path.exists(SEED):
        print("seed_import: no seed file, skipping"); return 0
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    smart_wallets.ensure_schema(conn)
    added = smart_wallets.seed_watch_wallets(conn, json.load(open(SEED)))
    conn.commit(); conn.close()
    print("seed_import: added %d seed_watch wallets" % added)
    return 0

if __name__ == "__main__":
    sys.exit(main())
