"""Add missing Demo Bank accounts to an existing CrossVault installation."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crossvault.core.database import SessionLocal
from crossvault.services.accounts import provision_accounts
from crossvault.services.cards import setup_issuer


if __name__ == "__main__":
    with SessionLocal.begin() as db:
        setup_issuer(db)
        provision_accounts(db)
    print("Demo Bank accounts ready. Existing balances preserved.")
