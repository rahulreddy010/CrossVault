"""Create the first CrossVault administrator using a hidden password prompt."""

from __future__ import annotations

import re
import sys
from getpass import getpass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import func, select

from crossvault.core.database import SessionLocal
from crossvault.core.models import User
from crossvault.core.passwords import hash_password


EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def main() -> None:
    name = input("Administrator name: ").strip()
    email = input("Administrator email: ").strip().lower()
    password = getpass("Administrator password (12+ characters): ")
    password_confirm = getpass("Confirm password: ")

    if len(name) < 2 or len(name) > 120:
        raise SystemExit("Name must contain 2–120 characters.")
    if not EMAIL_PATTERN.fullmatch(email) or len(email) > 255:
        raise SystemExit("Enter a valid email address (up to 255 characters).")
    if len(password) < 12 or len(password) > 128:
        raise SystemExit("Password must contain 12–128 characters.")
    if password != password_confirm:
        raise SystemExit("The passwords do not match.")

    with SessionLocal.begin() as session:
        exists = session.scalar(select(User.id).where(func.lower(User.email) == email))
        if exists is not None:
            raise SystemExit("That email already has a CrossVault account; no account was changed.")
        session.add(User(full_name=name, email=email, password_hash=hash_password(password), role="admin"))

    print(f"Administrator account created for {email}.")


if __name__ == "__main__":
    main()
