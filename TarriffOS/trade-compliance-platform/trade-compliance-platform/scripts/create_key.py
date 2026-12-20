"""Generate an API key.   python -m scripts.create_key --owner acme --tier pro [--quota 5000]"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.auth import create_api_key  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.database import Database, Repos  # noqa: E402
from app.models.schemas import Tier  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Create a Free / Pro / Enterprise API key (shown once).")
    ap.add_argument("--owner", required=True, help="Customer or account name")
    ap.add_argument("--tier", choices=[t.value for t in Tier], default="free")
    ap.add_argument("--quota", type=int, default=None, help="Override the tier's monthly quota")
    ap.add_argument("--db", default=get_settings().database_path)
    args = ap.parse_args()
    db = Database(args.db)
    db.init_schema()
    key = create_api_key(Repos.create(db), args.owner, Tier(args.tier), args.quota)
    quota = args.quota if args.quota is not None else get_settings().quota_for_tier(args.tier)
    print(f"Owner : {args.owner}\nTier  : {args.tier}  (monthly quota: {quota})\nAPI key (store it now, it cannot be recovered):\n\n  {key}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
